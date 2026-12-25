"""Exercises: the one table where the two identifier spaces cannot meet.

An imported workout carries its source's identifier; Google keys each one by
resource name. Neither can collide with the other, so the same session would
insert twice rather than being corrected - which is why identity is settled
here.
"""

from datetime import date
from unittest.mock import patch

import pytest

from google_health_mcp import db
from google_health_mcp.tools import google_sync


def _exercise(
    name="users/me/dataTypes/exercise/dataPoints/fake-1",
    start="2026-03-15T09:43:50Z",
    offset="3600s",
    duration="1576.800s",
    display="Cycle",
    metrics=None,
    device="Fictional Watch",
):
    point = {
        "exercise": {
            "displayName": display,
            "exerciseType": "BIKING",
            "activeDuration": duration,
            "interval": {"startTime": start, "startUtcOffset": offset},
            "metricsSummary": metrics if metrics is not None else {"caloriesKcal": 89},
        }
    }
    if name is not None:
        point["name"] = name
    if device is not None:
        point["dataSource"] = {"device": {"displayName": device}}
    return point


@pytest.fixture
def sync(tmp_db):
    def run(points):
        with patch.object(google_sync.api, "list_google_data_points", return_value=points):
            count = google_sync.sync_exercises(tmp_db, date(2026, 3, 1), date(2026, 4, 1))
        tmp_db.commit()
        return count

    return run


class TestIdentity:
    def test_a_workout_is_keyed_by_its_resource_name(self, tmp_db, sync):
        sync([_exercise(name="users/me/dataTypes/exercise/dataPoints/abc")])
        rows = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")
        assert rows[0]["log_id"] == "users/me/dataTypes/exercise/dataPoints/abc"

    def test_a_workout_with_no_identifier_is_skipped(self, tmp_db, sync):
        """An empty id is not an identity: every such workout would overwrite the last."""
        assert sync([_exercise(name=None)]) == 0
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01") == []

    def test_re_syncing_corrects_rather_than_duplicating(self, tmp_db, sync):
        sync([_exercise(metrics={"caloriesKcal": 89})])
        sync([_exercise(metrics={"caloriesKcal": 95})])
        rows = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")
        assert len(rows) == 1
        assert rows[0]["calories"] == 95

    def test_a_day_an_earlier_provider_recorded_is_left_to_it(self, tmp_db, sync):
        """The two id spaces cannot collide, so the same session lands twice.

        Nothing stored can tell that it is the same session either: workouts
        mirrored from another service collide on (start_time, duration, name),
        so deduping on it would delete real rows.
        Days another provider already covered are therefore skipped.
        """
        db.save_exercise(tmp_db, "1234567", {"date": "2026-03-15", "name": "Ride", "calories": 90})
        tmp_db.commit()

        assert sync([_exercise()]) == 0
        rows = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")
        assert len(rows) == 1
        assert rows[0]["log_id"] == "1234567"
        assert rows[0]["calories"] == 90

    def test_a_day_the_earlier_provider_missed_is_still_filled(self, tmp_db, sync):
        """Per day, not a cut-off date: a day it never recorded has nothing to duplicate.

        The gap is deliberately *inside* the earlier provider's history - a
        workout after its last day would be stored under either rule, so it
        would not tell the two apart.
        """
        db.save_exercise(tmp_db, "1234567", {"date": "2026-03-20", "name": "Ride"})
        tmp_db.commit()

        assert sync([_exercise(start="2026-03-15T09:43:50Z")]) == 1
        assert len(db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")) == 2

    def test_an_install_with_no_earlier_history_takes_everything(self, tmp_db, sync):
        assert sync([_exercise()]) == 1


class TestTheFields:
    def test_the_duration_is_seconds_rounded_to_minutes(self, tmp_db, sync):
        """activeDuration is a string like '1576.800s'; the column is minutes."""
        sync([_exercise(duration="1576.800s")])
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]["duration_min"] == 26

    def test_a_malformed_duration_is_absent_rather_than_zero(self, tmp_db, sync):
        sync([_exercise(duration="not-a-duration")])
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]["duration_min"] is None

    def test_distance_converts_from_millimetres(self, tmp_db, sync):
        sync([_exercise(metrics={"distanceMillimeters": "5000000"})])
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]["distance_km"] == 5.0

    def test_calories_are_kept_as_sent(self, tmp_db, sync):
        sync([_exercise(metrics={"caloriesKcal": 89.6})])
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]["calories"] == 89.6

    def test_metrics_a_workout_lacks_stay_absent(self, tmp_db, sync):
        """Steps and distance are absent on some exercise types, present on others."""
        sync([_exercise(metrics={"caloriesKcal": 89})])
        row = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]
        assert row["calories"] == 89
        assert row["steps"] is None
        assert row["distance_km"] is None

    def test_the_device_becomes_the_source(self, tmp_db, sync):
        """That column already held whatever logged a workout."""
        sync([_exercise(device="Fictional Watch")])
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]["source"] == (
            "Fictional Watch"
        )

    def test_the_date_is_local_not_utc(self, tmp_db, sync):
        """A workout starting at 00:30 local belongs to that day."""
        sync([_exercise(start="2026-03-15T23:30:00Z", offset="3600s")])
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]["date"] == "2026-03-16"

    def test_the_display_name_is_preferred_over_the_enum(self, tmp_db, sync):
        sync([_exercise(display="Cycle")])
        assert db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")[0]["name"] == "Cycle"


# Fictional throughout.
_METRICS = {
    "caloriesKcal": 89,
    "averagePaceSecondsPerMeter": 0.25,
    "elevationGainMillimeters": 12000,
    "heartRateZoneDurations": {"lightTime": "600s", "peakTime": "0s"},
}
_SPLIT = {
    "startTime": "2026-03-15T09:43:50Z",
    "endTime": "2026-03-15T09:53:50Z",
    "splitType": "DISTANCE",
    "metricsSummary": {"distanceMillimeters": 1000000},
}


def _full_exercise():
    point = _exercise(metrics=_METRICS)
    point["exercise"].update(
        {
            "interval": {
                "startTime": "2026-03-15T09:43:50Z",
                "startUtcOffset": "3600s",
                "endTime": "2026-03-15T10:10:07Z",
                "endUtcOffset": "7200s",
            },
            "notes": "fictional note",
            "createTime": "2026-03-15T10:11:00Z",
            "updateTime": "2026-03-15T10:12:00Z",
            "exerciseMetadata": {"hasGps": True},
            "exerciseEvents": [{"eventTime": "2026-03-15T09:43:50Z", "exerciseEventType": "START"}],
            "splits": [_SPLIT],
            "splitSummaries": [_SPLIT, _SPLIT],
        }
    )
    return point


class TestEverythingElseAWorkoutCarries:
    """Stored as Google sent it, where the columns above keep a few figures."""

    def test_each_field_is_stored(self, tmp_db, sync):
        point = _full_exercise()
        sync([point])
        (row,) = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")
        assert row["end_time"] == "2026-03-15T10:10:07Z"
        assert row["start_utc_offset"] == "3600s"
        assert row["end_utc_offset"] == "7200s"
        assert row["active_seconds"] == 1576.8
        assert row["notes"] == "fictional note"
        assert row["create_time"] == "2026-03-15T10:11:00Z"
        assert row["update_time"] == "2026-03-15T10:12:00Z"
        assert row["metrics_summary"] == _METRICS
        assert row["exercise_metadata"] == {"hasGps": True}
        assert row["data_source"] == point["dataSource"]
        assert row["exercise_events"] == point["exercise"]["exerciseEvents"]
        assert row["splits"] == [_SPLIT]
        assert row["split_summaries"] == [_SPLIT, _SPLIT]

    def test_what_a_workout_lacks_is_stored_as_absent(self, tmp_db, sync):
        """An id-keyed row withdraws what Google stopped sending, rather than
        keeping an older copy of it."""
        sync([_full_exercise()])
        bare = _exercise(device=None)
        bare["exercise"]["interval"] = {"startTime": "2026-03-15T09:43:50Z"}
        del bare["exercise"]["metricsSummary"]
        del bare["exercise"]["activeDuration"]
        sync([bare])
        (row,) = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")
        for column in (
            "end_time",
            "start_utc_offset",
            "end_utc_offset",
            "active_seconds",
            "metrics_summary",
            "notes",
            "create_time",
            "update_time",
            "exercise_metadata",
            "exercise_events",
            "splits",
            "split_summaries",
            "data_source",
        ):
            assert row[column] is None, column

    def test_an_empty_array_is_stored_as_absent(self, tmp_db, sync):
        point = _full_exercise()
        point["exercise"]["splits"] = []
        point["exercise"]["exerciseMetadata"] = {}
        sync([point])
        (row,) = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")
        assert row["splits"] is None
        assert row["exercise_metadata"] is None

    def test_an_unreadable_stored_value_reads_as_absent(self, tmp_db):
        db.save_exercise(tmp_db, "x", {"date": "2026-03-15", "name": "Ride", "splits": "{not json"})
        tmp_db.commit()
        (row,) = db.query_exercises(tmp_db, "2026-03-01", "2026-04-01")
        assert row["splits"] is None
        assert row["name"] == "Ride"


async def _call_exercises(db_path, **kwargs):
    import json

    from google_health_mcp.tools.exercise_tools import health_get_exercises

    with (
        patch("google_health_mcp.helpers.GOOGLE_CLIENT_PATH") as client,
        patch("google_health_mcp.helpers.GOOGLE_TOKENS_PATH") as tokens,
        patch("google_health_mcp.tools.exercise_tools.refresh_before_query"),
        patch.object(db, "DB_PATH", db_path),
    ):
        client.exists.return_value = True
        tokens.exists.return_value = True
        return json.loads(
            await health_get_exercises(start_date="2026-03-01", end_date="2026-04-01", **kwargs)
        )


class TestTheToolKeepsTheLongArraysBehindAFlag:
    @pytest.fixture
    def db_path(self, tmp_db, sync):
        from pathlib import Path

        sync([_full_exercise()])
        return Path(tmp_db.execute("PRAGMA database_list").fetchone()[2])

    async def test_by_default_it_counts_them(self, db_path):
        (entry,) = (await _call_exercises(db_path))["exercises"]
        for key in ("exercise_events", "splits", "split_summaries"):
            assert key not in entry
        assert entry["detail_counts"] == {
            "exercise_events": 1,
            "splits": 1,
            "split_summaries": 2,
        }
        assert entry["metrics_summary"] == _METRICS

    async def test_it_returns_them_when_asked(self, db_path):
        (entry,) = (await _call_exercises(db_path, include_detail=True))["exercises"]
        assert entry["splits"] == [_SPLIT]
        assert len(entry["split_summaries"]) == 2
        assert entry["detail_counts"]["split_summaries"] == 2


async def test_a_workout_with_nothing_stored_counts_null_rather_than_nought(tmp_db):
    """As health_get_ecg reports an absent trace: none stored is not a count of zero."""
    from pathlib import Path

    db.save_exercise(tmp_db, "1234567", {"date": "2026-03-15", "name": "Ride"})
    tmp_db.commit()
    db_path = Path(tmp_db.execute("PRAGMA database_list").fetchone()[2])
    (entry,) = (await _call_exercises(db_path))["exercises"]
    assert entry["detail_counts"] == {
        "exercise_events": None,
        "splits": None,
        "split_summaries": None,
    }


def test_a_total_of_decimal_calories_carries_no_float_noise(tmp_db):
    from google_health_mcp.tools.analysis_tools import _trend_exercises

    for i, kcal in enumerate((312.4, 201.7, 100.1)):
        db.save_exercise(tmp_db, f"log{i}", {"date": "2026-03-15", "calories": kcal})
    tmp_db.commit()
    (period,) = _trend_exercises(tmp_db, "2026-03-01", "2026-03-31", "monthly")["periods"]
    assert period["total_calories"] == 614.2


class TestTheToolHandsOutTheIdTheDeleteToolTakes:
    """A workout whose create reply was lost is found by a read, then deleted by its id."""

    async def test_a_synced_workout_carries_its_short_id(self, tmp_db, sync):
        from pathlib import Path

        sync([_exercise(name="users/4242/dataTypes/exercise/dataPoints/wrk-9")])
        db_path = Path(tmp_db.execute("PRAGMA database_list").fetchone()[2])
        (entry,) = (await _call_exercises(db_path))["exercises"]
        assert entry["entry_id"] == "wrk-9"

    async def test_an_imported_workout_has_none(self, tmp_db):
        from pathlib import Path

        db.save_exercise(tmp_db, "1234567", {"date": "2026-03-15", "name": "Ride"})
        tmp_db.commit()
        db_path = Path(tmp_db.execute("PRAGMA database_list").fetchone()[2])
        (entry,) = (await _call_exercises(db_path))["exercises"]
        assert entry["entry_id"] is None
