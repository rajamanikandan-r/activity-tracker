#!/usr/bin/env python3
"""
garmin_sync.py — pulls today's steps, sleep, and activities from Garmin
Connect and writes them into the activity-tracker Firestore database.

Matching the existing app's data model:
  collection: activities  → one document per logged event
  collection: actions     → action definitions (pre-seeded in the app)

Run manually:
    python3 garmin_sync.py

Run for a specific date (YYYY-MM-DD):
    python3 garmin_sync.py 2026-11-20

Dry-run (print only, no Firestore writes):
    python3 garmin_sync.py --dry-run
"""

import sys
import os
import json
import time
from datetime import date, datetime, timezone, timedelta

# ── Load .env from same directory ────────────────────────────────────────────
_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_ENV_FILE):
    with open(_ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

GARMIN_API_KEY     = os.environ.get("GARMIN_API_KEY", "")
FIREBASE_KEY_PATH  = os.environ.get("FIREBASE_KEY_PATH", "")
FIREBASE_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "acitivity-tracker")

# ── CLI args ──────────────────────────────────────────────────────────────────
dry_run = "--dry-run" in sys.argv

# When a date is passed manually, use it for all data types.
# When running normally (cron), sleep = today, steps & activities = yesterday.
manual_date = None
for arg in sys.argv[1:]:
    if arg != "--dry-run" and len(arg) == 10 and arg[4] == "-":
        manual_date = arg
        break

if manual_date:
    sleep_date     = manual_date
    activity_date  = manual_date
else:
    sleep_date     = date.today().isoformat()
    activity_date  = (date.today() - timedelta(days=1)).isoformat()

print(f"\n{'[DRY RUN] ' if dry_run else ''}Syncing Garmin data")
print(f"  Sleep date:    {sleep_date}")
print(f"  Activity date: {activity_date}\n")

# ── Validate config ───────────────────────────────────────────────────────────
if not GARMIN_API_KEY or GARMIN_API_KEY == "PASTE_YOUR_NEW_KEY_HERE":
    print("ERROR: GARMIN_API_KEY is not set in ~/.config/garmin-sync/.env")
    sys.exit(1)

if not dry_run and not os.path.exists(FIREBASE_KEY_PATH):
    print(f"ERROR: Firebase key not found at {FIREBASE_KEY_PATH}")
    print("Download it from: Firebase Console → Project settings → Service accounts → Generate new private key")
    sys.exit(1)

# ── Garmin auth ───────────────────────────────────────────────────────────────
import requests

print("Authenticating with Garmin...")
token_resp = requests.post(
    "https://personal.connectapi.garmin.com/personalapitoken-service/personal-api/personal-api-key/token",
    headers={"Authorization": f"ApiKey {GARMIN_API_KEY}"}
)
if token_resp.status_code != 200:
    print(f"ERROR: Garmin auth failed ({token_resp.status_code}): {token_resp.text}")
    sys.exit(1)

# Token may come back as plain text or JSON
raw = token_resp.text.strip()
try:
    token_data = token_resp.json()
    access_token = token_data.get("access_token") or token_data.get("token") or raw
except Exception:
    access_token = raw

GARMIN_HEADERS = {
    "Authorization": f"Bearer {access_token}",
    "Accept": "application/json"
}
BASE = "https://personal.connectapi.garmin.com"
print("  ✓ Garmin authenticated\n")


def garmin_get(path, params=None):
    """Make a GET request to the Garmin Personal API."""
    url = BASE + path
    r = requests.get(url, headers=GARMIN_HEADERS, params=params)
    if r.status_code == 200:
        try:
            return r.json()
        except Exception:
            return {}
    print(f"  WARN: GET {path} returned {r.status_code}")
    return None


# ── Firestore init ────────────────────────────────────────────────────────────
db = None
if not dry_run:
    import firebase_admin
    from firebase_admin import credentials, firestore as fs

    cred = credentials.Certificate(FIREBASE_KEY_PATH)
    firebase_admin.initialize_app(cred, {"projectId": FIREBASE_PROJECT_ID})
    db = fs.client()
    print("  ✓ Firestore connected\n")


def now_ms():
    return int(time.time() * 1000)


def upsert(doc_id, data):
    """Write (merge) a document to Firestore, or just print in dry-run mode."""
    if dry_run:
        print(f"    [DRY RUN] Would write activities/{doc_id}:")
        print(f"      {json.dumps(data, indent=6, default=str)}")
        return
    db.collection("activities").document(doc_id).set(data, merge=True)
    print(f"    ✓ Written to Firestore: activities/{doc_id}")


def ensure_action(action_id, name, action_type, category, fields):
    """Create the action definition if it doesn't already exist."""
    if dry_run:
        print(f"    [DRY RUN] Would ensure action: {action_id} ({name})")
        return
    ref = db.collection("actions").document(action_id)
    if not ref.get().exists:
        ref.set({
            "id": action_id,
            "name": name,
            "type": action_type,
            "category": category,
            "fields": fields
        })
        print(f"    ✓ Created action: {action_id}")


# ── Ensure Garmin action types exist in Firestore ────────────────────────────
print("Ensuring Garmin action types exist...")
ensure_action("garmin-steps", "Steps (Garmin)", "good", "Fitness",  ["notes"])
ensure_action("garmin-sleep", "Sleep (Garmin)", "good", "Recovery", ["duration", "notes"])
# Garmin activities are logged under the existing 'exercise' action — no new action needed.
print()

# ═══════════════════════════════════════════════════════════════════════════════
# 1. STEPS  (daily summary)
# ═══════════════════════════════════════════════════════════════════════════════
print("── Steps & Daily Summary ──────────────────────────────────────────────")
summary = garmin_get("/usersummary-service/usersummary/daily", {"calendarDate": activity_date})
if summary:
    steps         = summary.get("totalSteps", 0)
    calories      = summary.get("totalKilocalories", 0)
    active_min    = summary.get("highlyActiveSeconds", 0) // 60 + summary.get("activeSeconds", 0) // 60
    stress        = summary.get("averageStressLevel", None)
    body_battery  = summary.get("bodyBatteryMostRecentValue", None)
    distance_m    = summary.get("totalDistanceMeters", 0)
    distance_km   = round(distance_m / 1000, 2) if distance_m else 0

    notes_parts = [f"Steps: {steps:,}"]
    if calories:         notes_parts.append(f"Calories: {calories} kcal")
    if distance_km:      notes_parts.append(f"Distance: {distance_km} km")
    if active_min:       notes_parts.append(f"Active: {active_min} min")
    if stress is not None and stress >= 0:
        notes_parts.append(f"Stress: {stress}")
    if body_battery is not None:
        notes_parts.append(f"Body Battery: {body_battery}")

    doc = {
        "actionId":   "garmin-steps",
        "date":       activity_date,
        "timestamp":  now_ms(),
        "notes":      " | ".join(notes_parts),
        "source":     "garmin"
    }
    print(f"  Steps: {steps:,}  |  Distance: {distance_km} km  |  Active: {active_min} min")
    upsert(f"garmin-steps-{activity_date}", doc)
else:
    print("  No daily summary data returned (Garmin may not have synced yet)")
print()

# ═══════════════════════════════════════════════════════════════════════════════
# 2. SLEEP
# ═══════════════════════════════════════════════════════════════════════════════
print("── Sleep ───────────────────────────────────────────────────────────────")
sleep_data = garmin_get("/sleep-service/sleep/dailySleep", {"date": sleep_date})
if sleep_data:
    dto            = sleep_data.get("dailySleepDTO", sleep_data)
    sleep_seconds  = dto.get("sleepTimeSeconds", 0)
    sleep_hours    = round(sleep_seconds / 3600, 1)
    deep_seconds   = dto.get("deepSleepSeconds", 0)
    light_seconds  = dto.get("lightSleepSeconds", 0)
    rem_seconds    = dto.get("remSleepSeconds", 0)
    awake_seconds  = dto.get("awakeSleepSeconds", 0)
    score          = dto.get("sleepScores", {})
    overall_score  = score.get("overall", {}).get("value") if isinstance(score, dict) else None

    notes_parts = [f"Total: {sleep_hours}h"]
    if deep_seconds:   notes_parts.append(f"Deep: {round(deep_seconds/3600,1)}h")
    if rem_seconds:    notes_parts.append(f"REM: {round(rem_seconds/3600,1)}h")
    if light_seconds:  notes_parts.append(f"Light: {round(light_seconds/3600,1)}h")
    if awake_seconds:  notes_parts.append(f"Awake: {round(awake_seconds/60)}min")
    if overall_score:  notes_parts.append(f"Score: {overall_score}")

    doc = {
        "actionId":   "garmin-sleep",
        "date":       sleep_date,
        "timestamp":  now_ms(),
        "duration":   str(int(sleep_seconds // 60)),   # minutes, matches app schema
        "notes":      " | ".join(notes_parts),
        "source":     "garmin"
    }
    print(f"  Sleep: {sleep_hours}h  |  Deep: {round(deep_seconds/3600,1)}h  |  REM: {round(rem_seconds/3600,1)}h")
    upsert(f"garmin-sleep-{sleep_date}", doc)
else:
    print("  No sleep data returned")
print()

# ═══════════════════════════════════════════════════════════════════════════════
# 3. ACTIVITIES
# ═══════════════════════════════════════════════════════════════════════════════
print("── Activities ──────────────────────────────────────────────────────────")
activities = garmin_get(
    "/activitylist-service/activities/search/activities",
    {"limit": 10, "start": 0}
)
if activities and isinstance(activities, list):
    # Filter to activities on activity_date
    day_activities = [
        a for a in activities
        if (a.get("startTimeLocal") or "")[:10] == activity_date
    ]
    if not day_activities:
        print(f"  No activities recorded on {activity_date}")
    for act in day_activities:
        activity_id   = act.get("activityId", "")
        name          = act.get("activityName", "Unknown")
        type_key      = act.get("activityType", {}).get("typeKey", "unknown")
        duration_s    = act.get("duration", 0)
        duration_min  = int(duration_s // 60) if duration_s else 0
        distance_m    = act.get("distance", 0)
        distance_km   = round(distance_m / 1000, 2) if distance_m else 0
        avg_hr        = act.get("averageHR", None)
        calories      = act.get("calories", None)

        notes_parts = [f"{name}"]
        if distance_km:   notes_parts.append(f"Distance: {distance_km} km")
        if avg_hr:        notes_parts.append(f"Avg HR: {avg_hr} bpm")
        if calories:      notes_parts.append(f"Calories: {calories} kcal")
        notes_parts.append(f"Garmin ID: {activity_id}")

        doc = {
            "actionId":     "exercise",
            "date":         activity_date,
            "timestamp":    now_ms(),
            "exerciseType": type_key,
            "duration":     str(duration_min),
            "notes":        " | ".join(notes_parts),
            "source":       "garmin",
            "garminId":     str(activity_id)
        }
        print(f"  {name} ({type_key}) — {duration_min} min  |  {distance_km} km  |  HR: {avg_hr}")
        upsert(f"garmin-activity-{activity_id}", doc)
else:
    print("  No activities data returned")
print()

# ═══════════════════════════════════════════════════════════════════════════════
print("── Done ────────────────────────────────────────────────────────────────")
if dry_run:
    print("Dry run complete — nothing was written to Firestore.")
else:
    print(f"Sync complete. Sleep: {sleep_date}  |  Steps & activities: {activity_date}.")
print()
