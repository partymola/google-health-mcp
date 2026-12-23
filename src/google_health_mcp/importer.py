"""One-time import of exported JSON data files into the SQLite cache.

Usage:
    google-health-mcp import --data-dir /path/to/exported/json/
"""

import json
import logging
import sys
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)


def _carried(entry: dict, *fields: str) -> dict:
    """The fields an entry has a value for.

    A column named as None clears what is stored, and an import only adds, so
    a field that is missing or null is not named at all.
    """
    return {field: entry[field] for field in fields if entry.get(field) is not None}


def _is_date(value) -> bool:
    """Whether a value is a date written YYYY-MM-DD, the one form queries compare against."""
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def run_import(data_dir: Path):
    """Import all JSON data files from data_dir into the SQLite database."""
    from . import db
    from .tools.google_sync import PROVIDER

    if not data_dir.exists():
        print(f"Error: data directory not found: {data_dir}", file=sys.stderr)
        sys.exit(1)

    conn = db.get_db()
    total_imported = 0

    # --- heart_rate.json ---
    hr_file = data_dir / "heart_rate.json"
    if hr_file.exists():
        data = json.loads(hr_file.read_text())
        count = 0
        for ds, entry in data.items():
            if ds.startswith("_"):
                continue
            row = {"date": ds, **_carried(entry, "resting_hr")}
            if entry.get("heart_rate_zones") is not None:
                row["zones"] = json.dumps(entry["heart_rate_zones"])
            db.save_heart_rate_row(conn, row)
            count += 1
        conn.commit()
        db.log_sync(conn, "heart_rate", "import", count, f"imported from {hr_file.name}")
        print(f"  heart_rate: {count} days")
        total_imported += count
    else:
        print("  heart_rate.json: not found, skipping")

    # --- activity.json ---
    act_file = data_dir / "activity.json"
    if act_file.exists():
        data = json.loads(act_file.read_text())
        count = 0
        for ds, entry in data.items():
            if ds.startswith("_"):
                continue
            db.save_activity(
                conn,
                {
                    "date": ds,
                    **_carried(
                        entry,
                        "steps",
                        "calories_out",
                        "active_minutes",
                        "very_active_minutes",
                        "fairly_active_minutes",
                        "lightly_active_minutes",
                        "sedentary_minutes",
                        "floors",
                        "distance_km",
                    ),
                },
            )
            count += 1
        conn.commit()
        db.log_sync(conn, "activity", "import", count, f"imported from {act_file.name}")
        print(f"  activity: {count} days")
        total_imported += count
    else:
        print("  activity.json: not found, skipping")

    # --- exercises.json ---
    ex_file = data_dir / "exercises.json"
    if ex_file.exists():
        data = json.loads(ex_file.read_text())
        count = skipped = undated = 0
        # The file's workouts and Google's share no key, so the same one from
        # both would be held twice. The sync leaves an imported day alone in turn.
        google_days = {
            day
            for (day,) in conn.execute(
                "SELECT DISTINCT date FROM exercises WHERE provider = ?", (PROVIDER,)
            )
        }
        imported = {
            log_id
            for (log_id,) in conn.execute(
                "SELECT log_id FROM exercises WHERE provider IS NOT ?", (PROVIDER,)
            )
        }
        for log_id, entry in data.items():
            if log_id.startswith("_"):
                continue
            if not _is_date(entry.get("date")):
                undated += 1
                continue
            if entry["date"] in google_days and log_id not in imported:
                skipped += 1
                continue
            db.save_exercise(
                conn,
                log_id,
                {
                    "date": entry["date"],
                    **_carried(
                        entry,
                        "name",
                        "duration_min",
                        "calories",
                        "avg_hr",
                        "steps",
                        "distance_km",
                        "distance_unit",
                        "start_time",
                        "source",
                        "log_type",
                    ),
                },
            )
            count += 1
        conn.commit()
        db.log_sync(conn, "exercises", "import", count, f"imported from {ex_file.name}")
        left_out = f", {skipped} skipped on days that hold Google's workouts" if skipped else ""
        left_out += f", {undated} skipped with no usable date" if undated else ""
        print(f"  exercises: {count} entries{left_out}")
        total_imported += count
    else:
        print("  exercises.json: not found, skipping")

    # --- sleep.json ---
    sleep_file = data_dir / "sleep.json"
    if sleep_file.exists():
        data = json.loads(sleep_file.read_text())
        count = 0
        for ds, entry in data.items():
            if ds.startswith("_"):
                continue
            db.save_sleep(
                conn,
                {
                    "date": ds,
                    **_carried(
                        entry,
                        "total_minutes",
                        "efficiency",
                        "start_time",
                        "end_time",
                        "deep_minutes",
                        "light_minutes",
                        "rem_minutes",
                        "wake_minutes",
                    ),
                },
            )
            count += 1
        conn.commit()
        db.log_sync(conn, "sleep", "import", count, f"imported from {sleep_file.name}")
        print(f"  sleep: {count} nights")
        total_imported += count
    else:
        print("  sleep.json: not found, skipping")

    # --- weight.json ---
    weight_file = data_dir / "weight.json"
    if weight_file.exists():
        data = json.loads(weight_file.read_text())
        count = 0
        for ds, entry in data.items():
            if ds.startswith("_"):
                continue
            row = _carried(entry, "weight_kg", "bmi", "fat_pct")
            googles = db.google_columns(conn, "weight", ds, ds).get(ds, set())
            if googles & set(row):
                # A sync withdraws only what this lists, and these are now the import's.
                row["google_columns"] = json.dumps(sorted(googles - set(row)))
            db.save_weight(conn, {"date": ds, **row})
            count += 1
        conn.commit()
        db.log_sync(conn, "weight", "import", count, f"imported from {weight_file.name}")
        print(f"  weight: {count} entries")
        total_imported += count
    else:
        print("  weight.json: not found, skipping")

    # --- spo2.json ---
    spo2_file = data_dir / "spo2.json"
    if spo2_file.exists():
        data = json.loads(spo2_file.read_text())
        count = 0
        for ds, entry in data.items():
            if ds.startswith("_"):
                continue
            db.save_spo2(conn, {"date": ds, **_carried(entry, "avg", "min", "max")})
            count += 1
        conn.commit()
        db.log_sync(conn, "spo2", "import", count, f"imported from {spo2_file.name}")
        print(f"  spo2: {count} nights")
        total_imported += count
    else:
        print("  spo2.json: not found, skipping")

    # --- hrv.json ---
    hrv_file = data_dir / "hrv.json"
    if hrv_file.exists():
        data = json.loads(hrv_file.read_text())
        count = 0
        for ds, entry in data.items():
            if ds.startswith("_"):
                continue
            db.save_hrv(conn, {"date": ds, **_carried(entry, "daily_rmssd", "deep_rmssd")})
            count += 1
        conn.commit()
        db.log_sync(conn, "hrv", "import", count, f"imported from {hrv_file.name}")
        print(f"  hrv: {count} nights")
        total_imported += count
    else:
        print("  hrv.json: not found, skipping")

    conn.close()
    print(f"\nImport complete. {total_imported} total records imported.")
    print(f"Database: {db.DB_PATH}")
