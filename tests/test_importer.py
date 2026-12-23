"""Tests for JSON data importer."""

import json
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from google_health_mcp import db
from google_health_mcp.importer import run_import
from google_health_mcp.tools import google_sync


class TestImporter:
    """Test bulk JSON import."""

    def _write_json(self, path: Path, data: dict):
        path.write_text(json.dumps(data))

    def _run_import(self, data_dir, db_path):
        """Run import with db.get_db patched to use our test database."""
        with patch("google_health_mcp.db.DB_PATH", db_path):
            from google_health_mcp.importer import run_import

            run_import(data_dir)

    def test_import_heart_rate(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "heart_rate.json",
            {
                "2026-03-10": {
                    "resting_hr": 62,
                    "heart_rate_zones": [{"name": "Fat Burn", "minutes": 30}],
                },
                "2026-03-11": {"resting_hr": 64, "heart_rate_zones": []},
                "_metadata": {"ignore": True},
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_heart_rate(conn, "2026-03-10", "2026-03-11")
        assert len(rows) == 2
        assert rows[0]["resting_hr"] == 62
        conn.close()

    def test_import_activity(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "activity.json",
            {
                "2026-03-10": {
                    "steps": 8500,
                    "calories_out": 2300,
                    "active_minutes": 35,
                    "very_active_minutes": 15,
                    "fairly_active_minutes": 20,
                    "lightly_active_minutes": 180,
                    "sedentary_minutes": 600,
                    "floors": 7,
                    "distance_km": 6.2,
                },
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_activity(conn, "2026-03-10", "2026-03-10")
        assert len(rows) == 1
        assert rows[0]["steps"] == 8500
        conn.close()

    def test_import_sleep(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "sleep.json",
            {
                "2026-03-10": {
                    "total_minutes": 420,
                    "efficiency": 91,
                    "start_time": "2026-03-09T23:00:00",
                    "end_time": "2026-03-10T06:00:00",
                    "deep_minutes": 65,
                    "light_minutes": 200,
                    "rem_minutes": 100,
                    "wake_minutes": 55,
                },
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_sleep(conn, "2026-03-10", "2026-03-10")
        assert len(rows) == 1
        assert rows[0]["total_minutes"] == 420
        conn.close()

    def test_import_weight(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "weight.json",
            {
                "2026-03-10": {"weight_kg": 79.0, "bmi": 24.5, "fat_pct": 19.0},
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_weight(conn, "2026-03-10", "2026-03-10")
        assert len(rows) == 1
        assert rows[0]["weight_kg"] == 79.0
        conn.close()

    def test_import_exercises(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "exercises.json",
            {
                "log001": {
                    "date": "2026-03-10",
                    "name": "Walk",
                    "duration_min": 45,
                    "calories": 200,
                    "avg_hr": 105,
                    "steps": 5000,
                    "distance_km": 3.5,
                    "distance_unit": "Kilometer",
                    "start_time": "2026-03-10T08:00:00",
                    "source": "Tracker",
                    "log_type": "auto_detected",
                },
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_exercises(conn, "2026-03-10", "2026-03-10")
        assert len(rows) == 1
        assert rows[0]["name"] == "Walk"
        conn.close()

    def test_import_spo2(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "spo2.json",
            {
                "2026-03-10": {"avg": 96.5, "min": 93.0, "max": 99.0},
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_spo2(conn, "2026-03-10", "2026-03-10")
        assert len(rows) == 1
        assert rows[0]["avg"] == 96.5
        conn.close()

    def test_import_hrv(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "hrv.json",
            {
                "2026-03-10": {"daily_rmssd": 38.0, "deep_rmssd": 44.0},
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_hrv(conn, "2026-03-10", "2026-03-10")
        assert len(rows) == 1
        assert rows[0]["daily_rmssd"] == 38.0
        conn.close()

    def test_import_skips_metadata_keys(self, tmp_path):
        """Keys starting with '_' should be skipped."""
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        self._write_json(
            data_dir / "heart_rate.json",
            {
                "_fetched_at": "2026-03-15T10:00:00",
                "_source": "an-export",
                "2026-03-10": {"resting_hr": 62, "heart_rate_zones": []},
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        rows = db.query_heart_rate(conn, "2026-01-01", "2026-12-31")
        assert len(rows) == 1
        conn.close()

    def test_import_missing_files_skipped(self, tmp_path):
        """Import should succeed even if some JSON files are missing."""
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        # Only create one file
        self._write_json(
            data_dir / "weight.json",
            {
                "2026-03-10": {"weight_kg": 79.0, "bmi": 24.5, "fat_pct": 19.0},
            },
        )

        db_path = tmp_path / "test.db"
        self._run_import(data_dir, db_path)

        conn = db.get_db(db_path)
        assert len(db.query_weight(conn, "2026-03-10", "2026-03-10")) == 1
        assert len(db.query_heart_rate(conn, "2026-01-01", "2026-12-31")) == 0
        conn.close()

    def test_import_nonexistent_dir_exits(self, tmp_path):
        with pytest.raises(SystemExit):
            from google_health_mcp.importer import run_import

            run_import(tmp_path / "nonexistent")


_DAY = "2026-03-10"


@pytest.fixture
def import_over(tmp_path, monkeypatch):
    """Import files over a cache that already holds the rows given."""
    path = tmp_path / "cache.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    def run(rows, files):
        conn = db.get_db()
        for table, row in rows:
            db._upsert(conn, table, row)
        conn.commit()
        conn.close()
        for name, contents in files.items():
            (data_dir / f"{name}.json").write_text(json.dumps(contents))
        run_import(data_dir)
        return db.get_db()

    return run


class TestAnImportOverSyncedHistory:
    """An import adds what its files carry and clears nothing Google sent."""

    @pytest.mark.parametrize("sent_as_null", [False, True], ids=["missing", "null"])
    @pytest.mark.parametrize(
        "table,kept,carried",
        [
            ("heart_rate", {"resting_hr": 60}, {"heart_rate_zones": [{"name": "Peak"}]}),
            ("activity", {"steps": 900, "floors": 3}, {"active_minutes": 40}),
            ("sleep", {"total_minutes": 400, "deep_minutes": 50}, {"efficiency": 90}),
            ("weight", {"weight_kg": 70.0, "fat_pct": 20.0}, {"bmi": 22.0}),
            ("spo2", {"avg": 96.0}, {"min": 93.0, "max": 98.0}),
            ("hrv", {"daily_rmssd": 30.0}, {"deep_rmssd": 35.0}),
        ],
        ids=["heart_rate", "activity", "sleep", "weight", "spo2", "hrv"],
    )
    def test_a_field_the_file_lacks_keeps_its_value(
        self, import_over, table, kept, carried, sent_as_null
    ):
        entry = {**(dict.fromkeys(kept) if sent_as_null else {}), **carried}
        conn = import_over(
            [(table, {"date": _DAY, "provider": "google", **kept})], {table: {_DAY: entry}}
        )
        row = dict(conn.execute(f"SELECT * FROM {table}").fetchone())
        stored = {"zones": json.dumps(v) for v in carried.values()} if "zones" in row else carried
        assert {c: row[c] for c in (*kept, *stored)} == {**kept, **stored}

    @pytest.mark.parametrize("zones", [{}, {"heart_rate_zones": None}], ids=["missing", "null"])
    def test_zones_the_file_lacks_keep_their_value(self, import_over, zones):
        conn = import_over(
            [("heart_rate", {"date": _DAY, "zones": '[{"name": "Peak"}]'})],
            {"heart_rate": {_DAY: {"resting_hr": 61, **zones}}},
        )
        (row,) = db.query_heart_rate(conn, _DAY, _DAY)
        assert (row["resting_hr"], row["zones"]) == (61, [{"name": "Peak"}])

    def test_a_zero_in_the_file_is_a_value(self, import_over):
        conn = import_over(
            [("activity", {"date": _DAY, "floors": 3})], {"activity": {_DAY: {"floors": 0}}}
        )
        (row,) = db.query_activity(conn, _DAY, _DAY)
        assert row["floors"] == 0

    @pytest.mark.parametrize("table", ["heart_rate", "activity", "sleep", "weight", "spo2", "hrv"])
    def test_a_day_the_file_has_no_values_for_makes_no_row(self, import_over, table):
        conn = import_over([], {table: {_DAY: {}}})
        assert conn.execute(f"SELECT * FROM {table}").fetchall() == []

    def test_a_workout_field_the_file_lacks_keeps_its_value(self, import_over):
        conn = import_over(
            [("exercises", {"log_id": "9001", "date": _DAY, "name": "Run", "avg_hr": 120})],
            {"exercises": {"9001": {"date": _DAY, "duration_min": 30}}},
        )
        (row,) = db.query_exercises(conn, _DAY, _DAY)
        assert (row["name"], row["avg_hr"], row["duration_min"]) == ("Run", 120, 30)


class TestWorkoutsOnADayGoogleHolds:
    _GOOGLE = ("exercises", {"log_id": "users/1/x", "date": _DAY, "provider": "google"})

    def test_they_are_skipped_and_counted(self, import_over, capsys):
        conn = import_over(
            [self._GOOGLE],
            {
                "exercises": {
                    "9001": {"date": _DAY, "name": "Run"},
                    "9002": {"date": _DAY, "name": "Walk"},
                    "9003": {"date": "2026-03-11", "name": "Swim"},
                }
            },
        )
        rows = db.query_exercises(conn, "2026-03-01", "2026-03-31")
        assert [r["log_id"] for r in rows] == ["users/1/x", "9003"]
        said = capsys.readouterr().out
        assert "exercises: 1 entries, 2 skipped" in said
        assert "1 total records" in said
        (logged,) = conn.execute("SELECT records_added FROM sync_log").fetchone()
        assert logged == 1

    def test_one_an_import_already_stored_is_updated(self, import_over, capsys):
        """It is the import's own row under the same id, so it makes no second copy."""
        conn = import_over(
            [self._GOOGLE, ("exercises", {"log_id": "9001", "date": _DAY, "name": "Run"})],
            {
                "exercises": {
                    "9001": {"date": _DAY, "name": "Long run"},
                    "9002": {"date": _DAY, "name": "Walk"},
                }
            },
        )
        held = {r["log_id"]: r["name"] for r in db.query_exercises(conn, _DAY, _DAY)}
        assert held == {"users/1/x": None, "9001": "Long run"}
        assert "1 entries, 1 skipped" in capsys.readouterr().out

    def test_a_workout_under_googles_own_id_is_still_googles(self, import_over):
        conn = import_over(
            [self._GOOGLE], {"exercises": {"users/1/x": {"date": _DAY, "name": "Run"}}}
        )
        (row,) = db.query_exercises(conn, _DAY, _DAY)
        assert row["name"] is None

    def test_a_day_holding_only_imported_ones_still_takes_more(self, import_over, capsys):
        conn = import_over(
            [("exercises", {"log_id": "9001", "date": _DAY})],
            {"exercises": {"9002": {"date": _DAY, "name": "Walk"}}},
        )
        assert len(db.query_exercises(conn, _DAY, _DAY)) == 2
        assert "skipped" not in capsys.readouterr().out.split("exercises:")[1].splitlines()[0]


@pytest.mark.parametrize(
    "bad",
    [{}, {"date": None}, {"date": ""}, {"date": "10/03/2026"}, {"date": "20260310"}, {"date": 5}],
    ids=["missing", "null", "empty", "another-format", "compact", "number"],
)
def test_a_workout_with_no_usable_date_is_skipped_and_counted(import_over, capsys, bad):
    conn = import_over(
        [], {"exercises": {"9001": {"name": "Run", **bad}, "9002": {"date": _DAY, "name": "Walk"}}}
    )
    assert [r[0] for r in conn.execute("SELECT log_id FROM exercises")] == ["9002"]
    assert "1 entries, 1 skipped with no usable date" in capsys.readouterr().out


class TestAnImportedWeightIsNoLongerGoogles:
    """`google_columns` lists what a sync may withdraw once Google drops it."""

    _SYNCED = {
        "date": _DAY,
        "weight_kg": 70.0,
        "fat_pct": 20.0,
        "provider": "google",
        "google_columns": '["fat_pct", "weight_kg"]',
    }

    def test_it_stays_when_googles_weigh_in_is_deleted(self, import_over):
        conn = import_over([("weight", self._SYNCED)], {"weight": {_DAY: {"weight_kg": 70.4}}})
        with patch.object(google_sync.api, "list_google_data_points", return_value=[]):
            google_sync.sync_weight(conn, date(2026, 3, 1), date(2026, 3, 31))
        (row,) = db.query_weight(conn, _DAY, _DAY)
        assert (row["weight_kg"], row["fat_pct"]) == (70.4, None)

    @pytest.mark.parametrize(
        "entry,left",
        [
            ({"weight_kg": 70.4}, {"fat_pct"}),
            ({"weight_kg": 70.4, "fat_pct": 19.0}, set()),
            ({"weight_kg": None, "bmi": 22.0}, {"weight_kg", "fat_pct"}),
        ],
        ids=["one", "both", "neither"],
    )
    def test_only_the_columns_it_writes_leave_the_list(self, import_over, entry, left):
        conn = import_over([("weight", self._SYNCED)], {"weight": {_DAY: entry}})
        assert db.google_columns(conn, "weight", _DAY, _DAY) == {_DAY: left}


class TestTheImportRecordCarriesNoPath:
    """sync_log is kept, and doctor and the tools read it back.

    The directory being imported from is the user's own and is printed to
    their terminal; storing its absolute path is a different matter.
    """

    def test_the_note_names_the_file_not_its_path(self, tmp_path):
        """Every file the importer reads, not just the first.

        Each is a separate log_sync call, so pinning one leaves the other six
        free to write a full path.
        """
        import sqlite3

        data_dir = tmp_path / "MrPrivateName" / "export"
        data_dir.mkdir(parents=True)
        # One row each, so every branch of run_import writes its sync_log row.
        payloads = {
            "heart_rate.json": {"2026-03-10": {"resting_hr": 62, "heart_rate_zones": []}},
            "activity.json": {"2026-03-10": {"steps": 9000}},
            "exercises.json": {"log_1": {"date": "2026-03-10", "name": "Walk"}},
            "sleep.json": {"2026-03-10": {"total_minutes": 420}},
            "weight.json": {"2026-03-10": {"weight_kg": 70.0}},
            "spo2.json": {"2026-03-10": {"avg": 96.0}},
            "hrv.json": {"2026-03-10": {"daily_rmssd": 38.0}},
        }
        for name, payload in payloads.items():
            (data_dir / name).write_text(json.dumps(payload))

        db_path = tmp_path / "test.db"
        with patch("google_health_mcp.db.DB_PATH", db_path):
            from google_health_mcp.importer import run_import

            run_import(data_dir)

        conn = sqlite3.connect(db_path)
        notes = [r[0] for r in conn.execute("SELECT notes FROM sync_log").fetchall()]
        conn.close()

        assert len(notes) == len(payloads), f"not every branch logged: {notes}"
        for note in notes:
            assert "MrPrivateName" not in note
            assert "/" not in note
