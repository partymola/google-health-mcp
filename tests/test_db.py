"""Tests for the SQLite database layer."""

import json
import os
import sqlite3
import subprocess
import sys

import pytest

from google_health_mcp import db


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits; Windows uses ACLs")
class TestWhoCanReadTheCache:
    @pytest.fixture(autouse=True)
    def _permissive_umask(self):
        """The common default, under which a plain create is readable by everyone."""
        before = os.umask(0o022)
        yield
        os.umask(before)

    def _mode(self, path):
        return oct(path.stat().st_mode & 0o777)

    def test_a_new_cache_and_its_new_folder_are_the_owners_alone(self, tmp_path):
        path = tmp_path / "share" / "cache" / "health.db"
        db.get_db(path).close()
        assert (self._mode(path), self._mode(path.parent)) == ("0o600", "0o700")
        # Only the cache's own folder: the ones above it may be shared.
        assert self._mode(path.parent.parent) == "0o755"

    def test_a_folder_and_a_cache_that_exist_keep_their_modes(self, tmp_path):
        folder = tmp_path / "shared"
        folder.mkdir()
        folder.chmod(0o755)
        path = folder / "health.db"
        db.get_db(path).close()
        path.chmod(0o644)
        db.get_db(path).close()
        assert (self._mode(path), self._mode(folder)) == ("0o644", "0o755")

    def test_a_link_to_a_cache_not_made_yet_makes_a_private_one(self, tmp_path):
        target, link = tmp_path / "target.db", tmp_path / "link.db"
        link.symlink_to(target)
        db.get_db(link).close()
        assert self._mode(target) == "0o600"

    def test_an_in_memory_database_makes_no_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        db.get_db(":memory:").close()
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores modes")
    def test_a_cache_that_cannot_be_made_is_still_sqlites_error(self, tmp_path):
        tmp_path.chmod(0o500)
        try:
            with pytest.raises(sqlite3.OperationalError):
                db.get_db(tmp_path / "health.db")
        finally:
            tmp_path.chmod(0o700)

    def test_opening_a_cache_in_use_leaves_its_lock_held(self, tmp_path):
        """POSIX drops a process's locks on a file when it closes any descriptor of it."""
        path = tmp_path / "health.db"
        holder = db.get_db(path)
        holder.execute("BEGIN EXCLUSIVE")
        db._create_private(path)
        other = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sqlite3, sys\n"
                "sqlite3.connect(sys.argv[1], timeout=0).execute('BEGIN EXCLUSIVE')",
                str(path),
            ],
            capture_output=True,
            text=True,
        )
        holder.close()
        assert "database is locked" in other.stderr


class TestSchema:
    """Verify schema creation and table existence."""

    def test_tables_created(self, tmp_db):
        tables = tmp_db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = [t["name"] for t in tables]
        assert "heart_rate" in names
        assert "activity" in names
        assert "exercises" in names
        assert "sleep" in names
        assert "weight" in names
        assert "spo2" in names
        assert "hrv" in names
        assert "azm" in names
        assert "breathing_rate" in names
        assert "skin_temperature" in names
        assert "core_temperature" in names
        assert "cardio_fitness" in names
        assert "food_log" in names
        assert "sync_log" in names

    def test_exercises_date_index(self, tmp_db):
        indexes = tmp_db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='exercises'"
        ).fetchall()
        names = [i["name"] for i in indexes]
        assert "idx_exercises_date" in names

    def test_idempotent_schema(self, tmp_db):
        """Calling get_db again shouldn't fail (IF NOT EXISTS)."""
        db.get_db(tmp_db.execute("PRAGMA database_list").fetchone()[2])


class TestSaveAndQuery:
    """Test save + query round-trips for each data type."""

    def test_heart_rate_save_query(self, tmp_db):
        zones = [{"name": "Fat Burn", "minutes": 30}]
        db.save_heart_rate(tmp_db, "2026-03-15", 62, zones)
        tmp_db.commit()

        rows = db.query_heart_rate(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["resting_hr"] == 62
        assert rows[0]["zones"] == zones

    def test_heart_rate_zones_json_roundtrip(self, tmp_db):
        zones = [{"name": "Peak", "minutes": 5, "max": 200}]
        db.save_heart_rate(tmp_db, "2026-03-15", 70, zones)
        tmp_db.commit()
        rows = db.query_heart_rate(tmp_db, "2026-03-15", "2026-03-15")
        assert rows[0]["zones"][0]["max"] == 200

    def test_heart_rate_null_resting(self, tmp_db):
        db.save_heart_rate(tmp_db, "2026-03-15", None, [])
        tmp_db.commit()
        rows = db.query_heart_rate(tmp_db, "2026-03-15", "2026-03-15")
        assert rows[0]["resting_hr"] is None

    def test_activity_save_query(self, tmp_db):
        row = {
            "date": "2026-03-15",
            "steps": 10000,
            "calories_out": 2500,
            "active_minutes": 45,
            "very_active_minutes": 20,
            "fairly_active_minutes": 25,
            "lightly_active_minutes": 200,
            "sedentary_minutes": 500,
            "floors": 10,
            "distance_km": 7.5,
        }
        db.save_activity(tmp_db, row)
        tmp_db.commit()
        rows = db.query_activity(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["steps"] == 10000
        assert rows[0]["distance_km"] == 7.5

    def test_exercise_save_query(self, tmp_db):
        row = {
            "date": "2026-03-15",
            "name": "Running",
            "duration_min": 30,
            "calories": 350,
            "avg_hr": 145,
            "steps": 4000,
            "distance_km": 5.0,
            "distance_unit": "Kilometer",
            "start_time": "2026-03-15T07:00:00",
            "source": "Tracker",
            "log_type": "auto_detected",
        }
        db.save_exercise(tmp_db, "log123", row)
        tmp_db.commit()
        rows = db.query_exercises(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["name"] == "Running"
        assert rows[0]["log_id"] == "log123"

    def test_exercise_name_filter(self, tmp_db):
        db.save_exercise(
            tmp_db,
            "log1",
            {
                "date": "2026-03-15",
                "name": "Walk",
                "duration_min": 30,
                "calories": 150,
                "avg_hr": 100,
                "steps": 3000,
                "distance_km": 2.0,
                "distance_unit": "Kilometer",
                "start_time": "2026-03-15T08:00:00",
                "source": "Tracker",
                "log_type": "auto_detected",
            },
        )
        db.save_exercise(
            tmp_db,
            "log2",
            {
                "date": "2026-03-15",
                "name": "Cycling",
                "duration_min": 45,
                "calories": 400,
                "avg_hr": 130,
                "steps": None,
                "distance_km": 12.0,
                "distance_unit": "Kilometer",
                "start_time": "2026-03-15T17:00:00",
                "source": "Tracker",
                "log_type": "auto_detected",
            },
        )
        tmp_db.commit()

        walks = db.query_exercises(tmp_db, "2026-03-15", "2026-03-15", "Walk")
        assert len(walks) == 1
        assert walks[0]["name"] == "Walk"

        both = db.query_exercises(tmp_db, "2026-03-15", "2026-03-15", ["Walk", "Cycling"])
        assert len(both) == 2

        # A name is matched exactly here: deciding which stored names a
        # caller's filter means belongs above this layer.
        assert db.query_exercises(tmp_db, "2026-03-15", "2026-03-15", "walk") == []
        assert db.query_exercises(tmp_db, "2026-03-15", "2026-03-15", []) == []

        all_ex = db.query_exercises(tmp_db, "2026-03-15", "2026-03-15")
        assert len(all_ex) == 2

    def test_sleep_save_query(self, tmp_db):
        row = {
            "date": "2026-03-15",
            "total_minutes": 450,
            "efficiency": 92,
            "start_time": "2026-03-14T23:00:00",
            "end_time": "2026-03-15T06:30:00",
            "deep_minutes": 70,
            "light_minutes": 210,
            "rem_minutes": 110,
            "wake_minutes": 60,
        }
        db.save_sleep(tmp_db, row)
        tmp_db.commit()
        rows = db.query_sleep(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["efficiency"] == 92

    def test_weight_save_query(self, tmp_db):
        db.save_weight(
            tmp_db, {"date": "2026-03-15", "weight_kg": 78.5, "bmi": 24.2, "fat_pct": 18.5}
        )
        tmp_db.commit()
        rows = db.query_weight(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["weight_kg"] == 78.5

    def test_spo2_save_query(self, tmp_db):
        db.save_spo2(tmp_db, {"date": "2026-03-15", "avg": 96.5, "min": 93.0, "max": 99.0})
        tmp_db.commit()
        rows = db.query_spo2(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["avg"] == 96.5

    def test_hrv_save_query(self, tmp_db):
        db.save_hrv(tmp_db, {"date": "2026-03-15", "daily_rmssd": 38.5, "deep_rmssd": 45.0})
        tmp_db.commit()
        rows = db.query_hrv(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["daily_rmssd"] == 38.5

    def test_azm_save_query(self, tmp_db):
        db.save_azm(
            tmp_db,
            {
                "date": "2026-03-15",
                "total_minutes": 42,
                "fat_burn_minutes": 25,
                "cardio_minutes": 12,
                "peak_minutes": 5,
            },
        )
        tmp_db.commit()
        rows = db.query_azm(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["total_minutes"] == 42
        assert rows[0]["peak_minutes"] == 5

    def test_breathing_rate_save_query(self, tmp_db):
        db.save_breathing_rate(tmp_db, {"date": "2026-03-15", "breaths_per_min": 14.2})
        tmp_db.commit()
        rows = db.query_breathing_rate(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["breaths_per_min"] == 14.2

    def test_skin_temperature_save_query(self, tmp_db):
        db.save_skin_temperature(
            tmp_db,
            {
                "date": "2026-03-15",
                "nightly_relative": -0.3,
                "log_type": "dermal",
            },
        )
        tmp_db.commit()
        rows = db.query_skin_temperature(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["nightly_relative"] == -0.3
        assert rows[0]["log_type"] == "dermal"

    def test_core_temperature_save_query(self, tmp_db):
        db.save_core_temperature(
            tmp_db,
            {"datetime": "2026-03-15T08:00:00", "date": "2026-03-15", "temp_celsius": 37.4},
        )
        tmp_db.commit()
        rows = db.query_core_temperature(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["datetime"] == "2026-03-15T08:00:00"
        assert rows[0]["temp_celsius"] == 37.4

    def test_core_temperature_multiple_readings_same_day(self, tmp_db):
        """Several readings on one day must all survive (keyed by timestamp)."""
        db.save_core_temperature(
            tmp_db,
            {"datetime": "2026-03-15T08:00:00", "date": "2026-03-15", "temp_celsius": 37.4},
        )
        db.save_core_temperature(
            tmp_db,
            {"datetime": "2026-03-15T20:30:00", "date": "2026-03-15", "temp_celsius": 38.2},
        )
        tmp_db.commit()
        rows = db.query_core_temperature(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 2
        # Ordered by timestamp
        assert [r["temp_celsius"] for r in rows] == [37.4, 38.2]

    def test_core_temperature_same_timestamp_distinct_values_both_kept(self, tmp_db):
        """Two distinct readings sharing one second-resolution timestamp both survive."""
        db.save_core_temperature(
            tmp_db,
            {"datetime": "2026-03-15T08:00:00", "date": "2026-03-15", "temp_celsius": 37.4},
        )
        db.save_core_temperature(
            tmp_db,
            {"datetime": "2026-03-15T08:00:00", "date": "2026-03-15", "temp_celsius": 38.1},
        )
        tmp_db.commit()
        rows = db.query_core_temperature(tmp_db, "2026-03-15", "2026-03-15")
        # Ordered by (datetime, temp_celsius)
        assert [r["temp_celsius"] for r in rows] == [37.4, 38.1]

    def test_core_temperature_exact_repeat_corrects_rather_than_duplicating(self, tmp_db):
        """An exact (timestamp, value) repeat is the same reading, and a re-save updates it."""
        db.save_core_temperature(
            tmp_db,
            {"datetime": "2026-03-15T08:00:00", "date": "2026-03-15", "temp_celsius": 37.4},
        )
        db.save_core_temperature(
            tmp_db,
            {
                "datetime": "2026-03-15T08:00:00",
                "date": "2026-03-15",
                "temp_celsius": 37.4,
                "measurement_location": "MOUTH",
            },
        )
        tmp_db.commit()
        rows = db.query_core_temperature(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["measurement_location"] == "MOUTH"

    def test_cardio_fitness_save_query(self, tmp_db):
        db.save_cardio_fitness(
            tmp_db,
            {
                "date": "2026-03-15",
                "vo2_max_low": 38.0,
                "vo2_max_high": 42.0,
            },
        )
        tmp_db.commit()
        rows = db.query_cardio_fitness(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["vo2_max_low"] == 38.0
        assert rows[0]["vo2_max_high"] == 42.0

    def test_food_log_save_query(self, tmp_db):
        db.save_food_log(tmp_db, {"date": "2026-03-15", "calories_in": 2100, "water_ml": 1800.0})
        tmp_db.commit()
        rows = db.query_food_log(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["calories_in"] == 2100
        assert rows[0]["water_ml"] == 1800.0


class TestUpsert:
    """A writer that names a column wins, whatever the stored value was."""

    def test_heart_rate_upsert(self, tmp_db):
        db.save_heart_rate(tmp_db, "2026-03-15", 60, [])
        db.save_heart_rate(tmp_db, "2026-03-15", 65, [])
        tmp_db.commit()
        rows = db.query_heart_rate(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["resting_hr"] == 65

    def test_activity_upsert(self, tmp_db):
        db.save_activity(
            tmp_db,
            {
                "date": "2026-03-15",
                "steps": 5000,
                "calories_out": 2000,
                "active_minutes": 20,
                "very_active_minutes": 10,
                "fairly_active_minutes": 10,
                "lightly_active_minutes": 150,
                "sedentary_minutes": 700,
                "floors": 3,
                "distance_km": 3.5,
            },
        )
        db.save_activity(
            tmp_db,
            {
                "date": "2026-03-15",
                "steps": 12000,
                "calories_out": 2800,
                "active_minutes": 60,
                "very_active_minutes": 30,
                "fairly_active_minutes": 30,
                "lightly_active_minutes": 200,
                "sedentary_minutes": 400,
                "floors": 12,
                "distance_km": 9.0,
            },
        )
        tmp_db.commit()
        rows = db.query_activity(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["steps"] == 12000

    def test_exercise_upsert_same_log_id(self, tmp_db):
        db.save_exercise(
            tmp_db,
            "log1",
            {
                "date": "2026-03-15",
                "name": "Walk",
                "duration_min": 30,
                "calories": 150,
                "avg_hr": 100,
                "steps": 3000,
                "distance_km": 2.0,
                "distance_unit": "Kilometer",
                "start_time": "2026-03-15T08:00:00",
                "source": "Tracker",
                "log_type": "auto_detected",
            },
        )
        db.save_exercise(
            tmp_db,
            "log1",
            {
                "date": "2026-03-15",
                "name": "Walk",
                "duration_min": 45,
                "calories": 200,
                "avg_hr": 105,
                "steps": 4500,
                "distance_km": 3.0,
                "distance_unit": "Kilometer",
                "start_time": "2026-03-15T08:00:00",
                "source": "Tracker",
                "log_type": "auto_detected",
            },
        )
        tmp_db.commit()
        rows = db.query_exercises(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["duration_min"] == 45


def _seed_0x_era_rows(conn):
    """One day of rows holding values a later, partial writer has no source for."""
    db.save_sleep(
        conn,
        {
            "date": "2026-03-15",
            "total_minutes": 430,
            "efficiency": 91,
            "start_time": "2026-03-14T23:10:00",
            "end_time": "2026-03-15T06:40:00",
            "deep_minutes": 70,
            "light_minutes": 260,
            "rem_minutes": 100,
            "wake_minutes": 40,
            "sessions": 1,
        },
    )
    db.save_weight(conn, {"date": "2026-03-15", "weight_kg": 72.0, "bmi": 25.0, "fat_pct": 18.0})
    db.save_spo2(conn, {"date": "2026-03-15", "avg": 95.0, "min": 91.0, "max": 99.0})
    db.save_cardio_fitness(conn, {"date": "2026-03-15", "vo2_max_low": 38.0, "vo2_max_high": 42.0})
    db.save_exercise(
        conn,
        "log1",
        {
            "date": "2026-03-15",
            "name": "Walk",
            "duration_min": 30,
            "calories": 150,
            "avg_hr": 100,
            "steps": 3000,
            "distance_km": 2.0,
            "distance_unit": "Kilometer",
            "start_time": "2026-03-15T08:00:00",
            "source": "Tracker",
            "log_type": "auto_detected",
        },
    )
    conn.commit()


class TestAWriterKeepsWhatItDoesNotName:
    """A writer that names a subset of columns leaves the rest as they were.

    INSERT OR REPLACE is delete-then-insert, so a partial write nulls every
    column it does not name.
    """

    def test_sleep_efficiency_survives_a_writer_that_omits_it(self, tmp_db):
        _seed_0x_era_rows(tmp_db)
        db.save_sleep(tmp_db, {"date": "2026-03-15", "total_minutes": 440, "deep_minutes": 75})
        tmp_db.commit()
        row = db.query_sleep(tmp_db, "2026-03-15", "2026-03-15")[0]
        assert row["efficiency"] == 91
        assert row["total_minutes"] == 440
        assert row["deep_minutes"] == 75
        assert row["rem_minutes"] == 100

    def test_weight_bmi_survives_a_writer_that_omits_it(self, tmp_db):
        _seed_0x_era_rows(tmp_db)
        db.save_weight(tmp_db, {"date": "2026-03-15", "weight_kg": 71.5})
        tmp_db.commit()
        row = db.query_weight(tmp_db, "2026-03-15", "2026-03-15")[0]
        assert row["bmi"] == 25.0
        assert row["fat_pct"] == 18.0
        assert row["weight_kg"] == 71.5

    def test_spo2_bounds_survive_a_writer_that_supplies_only_an_average(self, tmp_db):
        _seed_0x_era_rows(tmp_db)
        db.save_spo2(tmp_db, {"date": "2026-03-15", "avg": 96.0})
        tmp_db.commit()
        row = db.query_spo2(tmp_db, "2026-03-15", "2026-03-15")[0]
        assert row["min"] == 91.0
        assert row["max"] == 99.0
        assert row["avg"] == 96.0

    def test_a_stored_vo2_max_range_survives_a_scalar_writer(self, tmp_db):
        _seed_0x_era_rows(tmp_db)
        db.save_cardio_fitness(tmp_db, {"date": "2026-03-15", "vo2_max_low": 39.0})
        tmp_db.commit()
        row = db.query_cardio_fitness(tmp_db, "2026-03-15", "2026-03-15")[0]
        assert row["vo2_max_high"] == 42.0
        assert row["vo2_max_low"] == 39.0

    def test_exercise_source_survives_a_writer_that_omits_it(self, tmp_db):
        _seed_0x_era_rows(tmp_db)
        db.save_exercise(tmp_db, "log1", {"date": "2026-03-15", "calories": 165})
        tmp_db.commit()
        row = db.query_exercises(tmp_db, "2026-03-15", "2026-03-15")[0]
        assert row["source"] == "Tracker"
        assert row["log_type"] == "auto_detected"
        assert row["calories"] == 165

    def test_a_named_column_is_still_corrected(self, tmp_db):
        """Preserving what is absent must not also freeze what is present."""
        _seed_0x_era_rows(tmp_db)
        db.save_sleep(tmp_db, {"date": "2026-03-15", "efficiency": 65})
        tmp_db.commit()
        assert db.query_sleep(tmp_db, "2026-03-15", "2026-03-15")[0]["efficiency"] == 65

    def test_a_named_column_can_still_be_cleared(self, tmp_db):
        """Omitted and explicitly None are different instructions, not one.

        COALESCE(excluded.col, col) would collapse them, leaving no way to
        withdraw a value a provider has retracted.
        """
        _seed_0x_era_rows(tmp_db)
        db.save_sleep(tmp_db, {"date": "2026-03-15", "efficiency": None})
        tmp_db.commit()
        assert db.query_sleep(tmp_db, "2026-03-15", "2026-03-15")[0]["efficiency"] is None

    def test_a_row_naming_only_its_key_leaves_the_day_alone(self, tmp_db):
        _seed_0x_era_rows(tmp_db)
        db.save_weight(tmp_db, {"date": "2026-03-15"})
        tmp_db.commit()
        row = db.query_weight(tmp_db, "2026-03-15", "2026-03-15")[0]
        assert row["weight_kg"] == 72.0
        assert row["bmi"] == 25.0

    def test_a_row_naming_only_its_key_stores_no_new_day(self, tmp_db):
        """An all-NULL row would report the day as synced and hold no data."""
        db.save_weight(tmp_db, {"date": "2026-03-20"})
        tmp_db.commit()
        assert db.query_weight(tmp_db, "2026-03-20", "2026-03-20") == []
        assert db.get_last_synced_date(tmp_db, "weight") is None

    def test_an_unknown_column_is_refused(self, tmp_db):
        """Column names reach the SQL text, so they are checked against the table."""
        with pytest.raises(ValueError, match="waist_cm"):
            db.save_weight(tmp_db, {"date": "2026-03-15", "waist_cm": 80.0})

    def test_a_row_without_its_key_is_refused(self, tmp_db):
        with pytest.raises(ValueError, match="date"):
            db.save_weight(tmp_db, {"weight_kg": 72.0})

    def test_a_key_named_but_left_none_is_refused(self, tmp_db):
        """Naming the key is not the same as identifying the row.

        SQLite accepts NULL in a TEXT primary key, so a check keyed on the
        column being present admits a row no later write can ever find again.
        """
        with pytest.raises(ValueError, match="date"):
            db.save_weight(tmp_db, {"date": None, "weight_kg": 72.0})


class TestEcgAndIrn:
    """The two tables keyed by an episode rather than by a day.

    Both are keyed by the reading's own identifier rather than by date: a
    day can hold several ECGs, and they have always arrived with an id, so
    there is no timestamp-and-value key to invent as core temperature has.
    """

    def test_an_ecg_round_trips_with_its_waveform(self, tmp_db):
        db.save_ecg(
            tmp_db,
            {
                "reading_id": "users/me/dataTypes/electrocardiogram/dataPoints/fake-1",
                "date": "2026-03-15",
                "start_time": "2026-03-15T08:00:00Z",
                "avg_bpm": 70,
                "classification": "NORMAL_SINUS_RHYTHM",
                "lead_number": 1,
                "sampling_hz": 250,
                "scaling_factor": 10000,
                "duration_sec": 30.0,
                "waveform": json.dumps([1, 2, 3]),
                "device_model": "Fictional Watch",
                "provider": "google",
            },
        )
        tmp_db.commit()
        rows = db.query_ecg(tmp_db, "2026-03-15", "2026-03-15", include_waveform=True)
        assert len(rows) == 1
        assert rows[0]["classification"] == "NORMAL_SINUS_RHYTHM"
        assert rows[0]["waveform"] == [1, 2, 3]

    def test_the_waveform_is_counted_rather_than_carried(self, tmp_db):
        """Handing thousands of samples to every reader is the wrong default."""
        db.save_ecg(
            tmp_db,
            {
                "reading_id": "fake-2",
                "date": "2026-03-15",
                "waveform": json.dumps([1, 2, 3]),
            },
        )
        tmp_db.commit()
        row = db.query_ecg(tmp_db, "2026-03-15", "2026-03-15")[0]
        assert "waveform" not in row
        assert row["waveform_samples"] == 3

    def test_a_reading_with_no_trace_counts_as_unknown_rather_than_nought(self, tmp_db):
        db.save_ecg(tmp_db, {"reading_id": "fake-3", "date": "2026-03-15"})
        tmp_db.commit()
        assert db.query_ecg(tmp_db, "2026-03-15", "2026-03-15")[0]["waveform_samples"] is None

    @pytest.mark.parametrize(
        "stored", ['{"samples": [1, 2, 3]}', "42", '"[1, 2, 3]"'], ids=["object", "number", "text"]
    )
    def test_a_trace_that_is_not_an_array_is_unknown_rather_than_empty(self, tmp_db, stored):
        """Well-formed JSON with no length would otherwise read as a flat trace."""
        db.save_ecg(tmp_db, {"reading_id": "fake-4", "date": "2026-03-15", "waveform": stored})
        tmp_db.commit()
        assert db.query_ecg(tmp_db, "2026-03-15", "2026-03-15")[0]["waveform_samples"] is None

    def test_an_empty_trace_counts_nought(self, tmp_db):
        db.save_ecg(tmp_db, {"reading_id": "fake-5", "date": "2026-03-15", "waveform": "[]"})
        tmp_db.commit()
        assert db.query_ecg(tmp_db, "2026-03-15", "2026-03-15")[0]["waveform_samples"] == 0

    def test_several_readings_on_one_day_are_all_kept(self, tmp_db):
        for n in range(3):
            db.save_ecg(tmp_db, {"reading_id": f"fake-{n}", "date": "2026-03-15"})
        tmp_db.commit()
        assert len(db.query_ecg(tmp_db, "2026-03-15", "2026-03-15")) == 3

    def test_re_saving_a_reading_corrects_it_rather_than_duplicating(self, tmp_db):
        db.save_ecg(tmp_db, {"reading_id": "fake-1", "date": "2026-03-15", "avg_bpm": 70})
        db.save_ecg(tmp_db, {"reading_id": "fake-1", "date": "2026-03-15", "avg_bpm": 72})
        tmp_db.commit()
        rows = db.query_ecg(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["avg_bpm"] == 72

    def test_an_irn_alert_round_trips(self, tmp_db):
        db.save_irn(
            tmp_db,
            {
                "alert_id": "fake-alert",
                "date": "2026-03-15",
                "start_time": "2026-03-15T02:00:00Z",
                "end_time": "2026-03-15T03:00:00Z",
                "alert_windows": json.dumps([{"start": "x"}]),
                "provider": "google",
            },
        )
        tmp_db.commit()
        rows = db.query_irn(tmp_db, "2026-03-15", "2026-03-15")
        assert len(rows) == 1
        assert rows[0]["end_time"] == "2026-03-15T03:00:00Z"


class TestDateRanges:
    """Test date range filtering in queries."""

    def test_query_returns_only_in_range(self, populated_db):
        rows = db.query_activity(populated_db, "2026-03-11", "2026-03-13")
        dates = [r["date"] for r in rows]
        assert "2026-03-10" not in dates
        assert "2026-03-11" in dates
        assert "2026-03-13" in dates
        assert "2026-03-14" not in dates

    def test_query_empty_range(self, populated_db):
        rows = db.query_activity(populated_db, "2025-01-01", "2025-01-31")
        assert rows == []

    def test_query_single_day(self, populated_db):
        rows = db.query_sleep(populated_db, "2026-03-12", "2026-03-12")
        assert len(rows) == 1


class TestSyncLog:
    """Test sync logging and last-synced-date lookups."""

    def test_log_sync(self, tmp_db):
        db.log_sync(tmp_db, "heart_rate", "ok", 10, "test")
        rows = tmp_db.execute("SELECT * FROM sync_log").fetchall()
        assert len(rows) == 1
        assert rows[0]["data_type"] == "heart_rate"
        assert rows[0]["records_added"] == 10

    def test_get_last_synced_date(self, populated_db):
        last = db.get_last_synced_date(populated_db, "activity")
        assert last == "2026-03-14"

    def test_get_last_synced_date_empty_table(self, tmp_db):
        last = db.get_last_synced_date(tmp_db, "activity")
        assert last is None

    def test_get_last_synced_date_unknown_type(self, tmp_db):
        last = db.get_last_synced_date(tmp_db, "unknown_type")
        assert last is None

    def test_get_last_attempted_date_empty(self, tmp_db):
        assert db.get_last_attempted_date(tmp_db, "food_log") is None

    def test_get_last_attempted_date_returns_latest_per_type(self, tmp_db):
        db.log_sync(tmp_db, "food_log", "ok", 0, last_date_attempted="2026-04-15")
        db.log_sync(tmp_db, "food_log", "ok", 0, last_date_attempted="2026-04-20")
        db.log_sync(tmp_db, "hrv", "ok", 5, last_date_attempted="2026-04-25")
        # Errors should be ignored
        db.log_sync(tmp_db, "food_log", "error", 0, last_date_attempted="2026-04-30")
        assert db.get_last_attempted_date(tmp_db, "food_log") == "2026-04-20"
        assert db.get_last_attempted_date(tmp_db, "hrv") == "2026-04-25"

    def test_get_last_attempted_date_ignores_null(self, tmp_db):
        # Old-style log entries (pre-migration) have no attempted date
        db.log_sync(tmp_db, "food_log", "ok", 0)
        assert db.get_last_attempted_date(tmp_db, "food_log") is None
