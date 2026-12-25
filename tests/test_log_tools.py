"""Tests for opt-in write tools, write API path, scopes, and doctor checks.

All fixtures use fictional data and fixed past dates (2026-03-10 / 2026-03-15).
"""

import contextlib
import http.client
import io
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import get_args
from unittest.mock import MagicMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from google_health_mcp import api, auth, config, doctor, helpers
from google_health_mcp.errors import (
    EntryNotFound,
    InvalidDateError,
    InvalidEntryError,
    RejectedEntry,
    WriteNotGranted,
)
from google_health_mcp.tools import log_tools, sync_tools

_READ_SCOPES = " ".join(
    f"{config.GOOGLE_SCOPE_PREFIX}{n}.readonly" for n in config.GOOGLE_SCOPE_READERS
)
_WRITE_SCOPES = " ".join(
    f"{config.GOOGLE_SCOPE_PREFIX}{n}.writeonly" for n in config.GOOGLE_SCOPE_WRITERS
)
_ALL_SCOPES = f"{_READ_SCOPES} {_WRITE_SCOPES}"


def _write_creds(scope: str | None = _ALL_SCOPES):
    """Write fictional client and token files to the isolated test credential directory."""
    config.GOOGLE_CLIENT_PATH.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "fake-client-id.apps.googleusercontent.com",
                    "client_secret": "fake-client-secret",
                }
            }
        )
    )
    tokens = {
        "access_token": "fake-access-token",
        "refresh_token": "fake-refresh-token",
        "expires_at": 9999999999.0,
    }
    if scope is not None:
        tokens["scope"] = scope
    config.GOOGLE_TOKENS_PATH.write_text(json.dumps(tokens))


def _fake_http_response(payload: dict):
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode()
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = None
    return resp


def _fake_http_error(code: int, body: dict | str = "") -> urllib.error.HTTPError:
    raw = json.dumps(body).encode() if isinstance(body, dict) else body.encode()
    return urllib.error.HTTPError(
        "https://health.googleapis.com/v4/users/me/dataTypes/nutrition-log/dataPoints",
        code,
        "Error",
        {},
        io.BytesIO(raw),
    )


#: The fixed "now" every write test runs at: noon local time a few days after
#: the fixture dates, so the 30-day lookback and the no-future rule both have
#: room either side. Local, because the timestamps the tests send are local:
#: a fixed-offset "now" puts "12:06" in the past east of it and "07:00 the day
#: before" in the future west of it.
def _local_noon() -> datetime:
    return datetime(2026, 3, 15, 12, 0).astimezone()


_NOW = _local_noon()


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch):
    # Resolved at call time, so a test that changes the zone gets its noon.
    monkeypatch.setattr(log_tools, "_now_local", _local_noon)


def _uncertain(outcome: str) -> str:
    """The unknown-result warning, written out so a change to it fails here."""
    return (
        f"The entry may or may not have been {outcome}. Before trying again, check with "
        "live=True over the entry's date (health_get_food_log also needs include_entries=True)."
    )


def _deleted_reply(data_type: str, entry_id: str, uid: str = "4242") -> dict:
    """The measured shape of a delete Google carried out (2026-12-24)."""
    return {
        "done": True,
        "response": {
            "@type": "type.googleapis.com/google.devicesandservices.health.v4."
            "BatchDeleteDataPointsResponse",
            "dataPoints": [
                {
                    "name": f"users/{uid}/dataTypes/{data_type}/dataPoints/{entry_id}",
                    "dataSource": {"recordingMethod": "MANUAL"},
                }
            ],
        },
    }


@pytest.fixture
def utc_plus_one():
    """Run in a fixed UTC+1 zone with no DST, so local and UTC differ by a known hour.

    A test in UTC cannot tell local time sent as UTC from a correct conversion.
    """
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available on this platform")
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Etc/GMT-1"  # POSIX sign: GMT-1 is UTC+1.
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def _urlopen_counting(calls: list, payload: dict | Exception):
    """A urlopen that records each request and answers `payload` or raises it."""

    def fake_urlopen(req, timeout=30):
        calls.append((req.full_url, json.loads(req.data.decode()) if req.data else None))
        if isinstance(payload, Exception):
            raise payload
        return _fake_http_response(payload)

    return fake_urlopen


class TestGoogleWriteClient:
    """Write requests never retry 5xx, unwrap Operations, and obey leak rules."""

    @pytest.mark.parametrize("code", [500, 502, 503])
    def test_a_write_is_never_retried_on_server_error(self, monkeypatch, code):
        _write_creds()
        calls = []
        sleeps = []

        def fake_urlopen(req, timeout=30):
            calls.append(req.full_url)
            raise _fake_http_error(code, {"error": {"message": "secret-food-name 999kcal"}})

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(api.time, "sleep", lambda s: sleeps.append(s))

        with pytest.raises(api.HealthAPIError) as exc_info:
            api.create_google_data_point("nutrition-log", {"nutritionLog": {}})

        assert len(calls) == 1
        assert sleeps == []
        msg = str(exc_info.value)
        assert str(code) in msg
        assert "nutrition-log create" in msg
        assert "may or may not have been recorded" in msg
        assert "live=True" in msg
        assert "secret-food-name" not in msg
        assert "999kcal" not in msg

    def test_a_400_on_write_raises_rejected_entry_with_no_body_leak(self, monkeypatch):
        _write_creds()
        sentinel = "CANARY_FOOD_SECRET_12345"

        def fake_urlopen(req, timeout=30):
            raise _fake_http_error(
                400, {"error": {"status": "INVALID_ARGUMENT", "message": f"bad field {sentinel}"}}
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(RejectedEntry) as exc_info:
            api.create_google_data_point("nutrition-log", {"nutritionLog": {}})

        msg = str(exc_info.value)
        assert "400" in msg
        assert "nutrition-log create" in msg
        assert sentinel not in msg
        assert "INVALID_ARGUMENT" not in msg

    def test_a_400_account_not_linked_stays_account_not_linked(self, monkeypatch):
        _write_creds()

        def fake_urlopen(req, timeout=30):
            raise _fake_http_error(
                400,
                {
                    "error": {
                        "status": "FAILED_PRECONDITION",
                        "details": [{"reason": "ACCOUNT_NOT_LINKED"}],
                    }
                },
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(api.AccountNotLinked):
            api.create_google_data_point("nutrition-log", {"nutritionLog": {}})

    def test_a_network_error_on_write_warns_about_uncertain_state(self, monkeypatch):
        _write_creds()

        def fake_urlopen(req, timeout=30):
            raise OSError("connection reset at /secret/local/path")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(api.HealthNetworkError) as exc_info:
            api.create_google_data_point("exercise", {"exercise": {}})

        msg = str(exc_info.value)
        assert "may or may not have been recorded" in msg
        assert "/secret/local/path" not in msg

    def test_create_unwraps_operation_and_strips_user_id(self, monkeypatch):
        _write_creds()
        secret_user_id = "888777666555"

        point_type = "type.googleapis.com/google.devicesandservices.health.v4.DataPoint"
        point_name = f"users/{secret_user_id}/dataTypes/nutrition-log/dataPoints/entry-42"

        def fake_urlopen(req, timeout=30):
            return _fake_http_response(
                {
                    "done": True,
                    "response": {
                        "@type": point_type,
                        "name": point_name,
                    },
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        entry_id = api.create_google_data_point("nutrition-log", {"nutritionLog": {}})
        assert entry_id == "entry-42"
        assert secret_user_id not in entry_id

    def test_operation_error_does_not_leak_payload(self, monkeypatch):
        _write_creds()

        def fake_urlopen(req, timeout=30):
            return _fake_http_response({"done": True, "error": {"message": "SECRET_INTERNAL_TEXT"}})

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(api.HealthAPIError) as exc_info:
            api.create_google_data_point("exercise", {"exercise": {}})

        assert "exercise create" in str(exc_info.value)
        assert "SECRET_INTERNAL_TEXT" not in str(exc_info.value)

    def test_incomplete_operation_is_reported(self, monkeypatch):
        _write_creds()

        def fake_urlopen(req, timeout=30):
            return _fake_http_response({"done": False})

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(api.HealthAPIError) as exc_info:
            api.create_google_data_point("exercise", {"exercise": {}})
        assert str(exc_info.value) == (
            f"Google did not confirm the exercise create. {_uncertain('recorded')}"
        )

    @pytest.mark.parametrize(
        "raw,expected",
        [
            (b"not json", f"Google returned an unreadable response. {_uncertain('recorded')}"),
            (b"[1, 2]", f"Google returned an unexpected response shape. {_uncertain('recorded')}"),
            (
                json.dumps({"done": True}).encode(),
                "Google's reply to the exercise create carried no usable entry id. "
                + _uncertain("recorded"),
            ),
            (
                json.dumps({"done": True, "response": {"name": "nonsense"}}).encode(),
                "Google's reply to the exercise create carried no usable entry id. "
                + _uncertain("recorded"),
            ),
            (
                json.dumps(
                    {"response": {"name": "users/1/dataTypes/exercise/dataPoints/w"}}
                ).encode(),
                f"Google did not confirm the exercise create. {_uncertain('recorded')}",
            ),
        ],
    )
    def test_a_200_that_does_not_confirm_a_create_may_have_saved_it(
        self, monkeypatch, raw, expected
    ):
        """The model must not log again an entry Google may already hold."""
        _write_creds()
        resp = MagicMock()
        resp.read.return_value = raw
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = None
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=30: resp)
        with pytest.raises(api.HealthAPIError) as exc_info:
            api.create_google_data_point("exercise", {"exercise": {}})
        assert str(exc_info.value) == expected

    def test_batch_delete_rebuilds_me_path_and_reads_the_measured_reply(self, monkeypatch):
        _write_creds()
        captured = {}

        def fake_urlopen(req, timeout=30):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode())
            return _fake_http_response(_deleted_reply("exercise", "ex-99"))

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        api.delete_google_data_point("exercise", "ex-99")
        assert captured["url"].endswith("/users/me/dataTypes/exercise/dataPoints:batchDelete")
        assert captured["body"] == {"names": ["users/me/dataTypes/exercise/dataPoints/ex-99"]}

    def test_offline_mode_refuses_write_before_any_request(self, monkeypatch):
        monkeypatch.setattr(config, "OFFLINE_MODE", True)
        with pytest.raises(api.HealthOfflineError):
            api.create_google_data_point("nutrition-log", {"nutritionLog": {}})


def _fake_catalog_food_point(
    food_id: str = "7001",
    name: str = "Fictional Oats",
    secret_uid: str = "91234567890",
) -> dict:
    """Build a fictional Google `food` DataPoint for offline catalog tests."""
    return {
        "name": f"users/{secret_uid}/dataTypes/food/dataPoints/{food_id}",
        "food": {
            "displayName": name,
            "brand": "Example Mills",
            "languageCode": "en_GB",
            "accessLevel": "FOOD_ACCESS_LEVEL_PUBLIC",
            "energyAvg": {"kcal": 370},
            "totalCarbohydrate": {"grams": 60.00000047683716},
            "totalFat": {"grams": 7.200000286102295},
            "nutrients": [
                {"nutrient": "PROTEIN", "quantity": {"grams": 13.5}},
                {"nutrient": "DIETARY_FIBER", "quantity": {"grams": 10.1}},
            ],
            "defaultServing": {
                "amount": 100,
                "foodMeasurementUnit": (
                    f"users/{secret_uid}/dataTypes/food-measurement-unit/dataPoints/147"
                ),
                "foodMeasurementUnitDisplayName": "gram",
                "multiplier": 0.01,
            },
            "servings": [
                {
                    "amount": 1,
                    "foodMeasurementUnit": (
                        f"users/{secret_uid}/dataTypes/food-measurement-unit/dataPoints/147"
                    ),
                    "foodMeasurementUnitDisplayName": "gram",
                    "multiplier": 0.01,
                },
                {
                    "amount": 1,
                    "foodMeasurementUnit": (
                        f"users/{secret_uid}/dataTypes/food-measurement-unit/dataPoints/304"
                    ),
                    "foodMeasurementUnitDisplayName": "serving",
                    "multiplier": 1,
                },
            ],
        },
    }


class TestSearchFoodsTool:
    """Behaviour and leak safety for `health_search_foods`."""

    async def test_searches_catalog_escapes_filter_and_strips_user_id(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        secret_uid = "91234567890"
        captured = {}

        def fake_urlopen(req, timeout=30):
            captured["url"] = req.full_url
            return _fake_http_response(
                {"dataPoints": [_fake_catalog_food_point("7001", 'Oats "Gold"', secret_uid)]}
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        raw = await log_tools.health_search_foods(query='Oats "Gold"')
        reply = json.loads(raw)

        assert "/users/me/dataTypes/food/dataPoints?" in captured["url"]
        assert "food.display_name+%3D+%22Oats+%5C%22Gold%5C%22%22" in captured["url"]
        assert reply["count"] == 1
        item = reply["foods"][0]
        assert item["food_id"] == "7001"
        assert item["name"] == 'Oats "Gold"'
        assert item["brand"] == "Example Mills"
        assert item["energy_kcal"] == 370
        assert item["protein_g"] == 13.5
        assert item["carbs_g"] == 60
        assert item["fat_g"] == 7.2
        assert item["default_serving"] == {
            "unit_id": "147",
            "unit": "gram",
            "amount": 100,
            "multiplier": 0.01,
        }
        assert [s["unit_id"] for s in item["servings"]] == ["147", "304"]
        assert secret_uid not in raw
        assert "users/" not in raw

    async def test_empty_search_returns_helpful_message(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        monkeypatch.setattr(
            urllib.request, "urlopen", lambda req, timeout=30: _fake_http_response({})
        )

        reply = json.loads(await log_tools.health_search_foods(query="nonexistent"))
        assert reply["count"] == 0
        assert reply["foods"] == []
        assert "No catalog foods" in reply["message"]

    @pytest.mark.parametrize("bad_query", ["", "   ", "oats\nDROP", "oats\x00"])
    async def test_invalid_query_refused_before_any_request(self, bad_query):
        _write_creds(scope=_READ_SCOPES)
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_search_foods(query=bad_query)
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)

    async def test_offline_mode_answers_cleanly(self, monkeypatch):
        monkeypatch.setattr(config, "OFFLINE_MODE", True)
        reply = json.loads(await log_tools.health_search_foods(query="oats"))
        assert reply["offline_mode"] is True
        assert "Offline mode" in reply["error"]


class TestLogFoodTool:
    """Behaviour, catalog verification, and payload shape for `health_log_food`."""

    async def test_verifies_catalog_item_logs_identified_food_and_strips_user_id(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        secret_uid = "91234567890"

        def fake_urlopen(req, timeout=30):
            calls.append((req.full_url, json.loads(req.data.decode()) if req.data else None))
            if "/dataTypes/food/dataPoints/7001" in req.full_url:
                return _fake_http_response(
                    _fake_catalog_food_point("7001", "Fictional Oats", secret_uid)
                )
            return _fake_http_response(
                {
                    "done": True,
                    "response": {
                        "name": f"users/{secret_uid}/dataTypes/nutrition-log/dataPoints/food-101",
                        "nutritionLog": {
                            "food": f"users/{secret_uid}/dataTypes/food/dataPoints/7001",
                            "foodDisplayName": "Fictional Oats",
                            "energy": {"kcal": 296},
                            "totalCarbohydrate": {"grams": 48},
                            "totalFat": {"grams": 5.76},
                            "nutrients": [
                                {"nutrient": "PROTEIN", "quantity": {"grams": 10.8}},
                            ],
                            "serving": {
                                "amount": 80,
                                "foodMeasurementUnit": (
                                    f"users/{secret_uid}/dataTypes/food-measurement-unit/"
                                    "dataPoints/147"
                                ),
                                "foodMeasurementUnitDisplayName": "gram",
                            },
                        },
                    },
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        raw = await log_tools.health_log_food(
            food_id="7001",
            amount=80,
            unit_id="147",
            meal_type="BREAKFAST",
            time="2026-03-10 08:15",
        )
        reply = json.loads(raw)

        assert len(calls) == 2
        assert calls[0][0].endswith("/users/me/dataTypes/food/dataPoints/7001")
        assert calls[0][1] is None
        assert calls[1][0].endswith("/users/me/dataTypes/nutrition-log/dataPoints")
        assert calls[1][1]["dataSource"] == {"recordingMethod": "MANUAL"}
        nl = calls[1][1]["nutritionLog"]
        assert nl["food"] == "users/me/dataTypes/food/dataPoints/7001"
        assert nl["serving"] == {
            "amount": 80,
            "foodMeasurementUnit": "users/me/dataTypes/food-measurement-unit/dataPoints/147",
        }
        assert nl["mealType"] == "BREAKFAST"
        assert "foodDisplayName" not in nl
        assert "energy" not in nl
        assert "nutrients" not in nl
        assert nl["interval"]["startTime"].endswith("Z")
        assert nl["interval"]["endTime"].endswith("Z")
        assert nl["interval"]["startUtcOffset"].endswith("s")
        assert nl["interval"]["endUtcOffset"].endswith("s")

        assert reply["data_type"] == "nutrition-log"
        assert reply["entry_id"] == "food-101"
        assert reply["date"] == "2026-03-10"
        assert reply["food_id"] == "7001"
        assert reply["food_name"] == "Fictional Oats"
        assert reply["serving"] == {"amount": 80, "unit_id": "147", "unit": "gram"}
        assert reply["energy_kcal"] == 296
        assert reply["protein_g"] == 10.8
        assert reply["carbs_g"] == 48
        assert reply["fat_g"] == 5.76
        assert "live=True" in reply["note"]
        assert secret_uid not in raw
        assert "users/" not in raw

    async def test_defaults_time_to_now_and_omits_optional_meal_type(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        fixed_now = datetime(2026, 3, 15, 13, 30, tzinfo=timezone(timedelta(hours=1)))
        monkeypatch.setattr(log_tools, "_now_local", lambda: fixed_now)
        captured = {}

        def fake_urlopen(req, timeout=30):
            if "/dataTypes/food/dataPoints/7001" in req.full_url:
                return _fake_http_response(_fake_catalog_food_point("7001", "Fictional Apple"))
            captured["body"] = json.loads(req.data.decode())
            return _fake_http_response(
                {
                    "done": True,
                    "response": {"name": "users/1/dataTypes/nutrition-log/dataPoints/f-1"},
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        raw = await log_tools.health_log_food(food_id="7001", amount=1, unit_id="304")
        reply = json.loads(raw)
        nl = captured["body"]["nutritionLog"]

        assert nl["interval"]["startTime"] == "2026-03-15T12:30:00Z"
        assert nl["interval"]["startUtcOffset"] == "3600s"
        assert nl["interval"]["endTime"] == "2026-03-15T12:30:01Z"
        assert "mealType" not in nl
        assert reply["date"] == "2026-03-15"
        assert reply["food_name"] == "Fictional Apple"
        assert reply["serving"] == {"amount": 1, "unit_id": "304", "unit": "serving"}

    async def test_refuses_unknown_catalog_food_before_write(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []

        def fake_urlopen(req, timeout=30):
            calls.append(req.full_url)
            raise _fake_http_error(404, {"error": {"status": "NOT_FOUND", "message": "secret"}})

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(ToolError, match="health_search_foods") as exc_info:
            await log_tools.health_log_food(food_id="999999", amount=100, unit_id="147")
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)
        assert len(calls) == 1
        assert "/dataTypes/food/dataPoints/999999" in calls[0]

    async def test_refuses_unsupported_unit_id_for_catalog_food_before_write(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []

        def fake_urlopen(req, timeout=30):
            calls.append(req.full_url)
            return _fake_http_response(_fake_catalog_food_point("7001", "Fictional Oats"))

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(ToolError, match="147 \\(gram\\)") as exc_info:
            await log_tools.health_log_food(food_id="7001", amount=100, unit_id="999")
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "kwargs,exc",
        [
            ({"food_id": "", "amount": 100, "unit_id": "147"}, InvalidEntryError),
            (
                {
                    "food_id": "users/me/dataTypes/food/dataPoints/7001",
                    "amount": 100,
                    "unit_id": "147",
                },
                InvalidEntryError,
            ),
            ({"food_id": "7001", "amount": 0, "unit_id": "147"}, InvalidEntryError),
            ({"food_id": "7001", "amount": -5, "unit_id": "147"}, InvalidEntryError),
            ({"food_id": "7001", "amount": True, "unit_id": "147"}, InvalidEntryError),
            ({"food_id": "7001", "amount": float("nan"), "unit_id": "147"}, InvalidEntryError),
            ({"food_id": "7001", "amount": 100, "unit_id": ""}, InvalidEntryError),
            (
                {
                    "food_id": "7001",
                    "amount": 100,
                    "unit_id": "users/me/dataTypes/food-measurement-unit/dataPoints/147",
                },
                InvalidEntryError,
            ),
            (
                {"food_id": "7001", "amount": 100, "unit_id": "147", "meal_type": "BRUNCH"},
                InvalidEntryError,
            ),
            (
                {"food_id": "7001", "amount": 100, "unit_id": "147", "time": "2026-02-30 12:00"},
                InvalidDateError,
            ),
            (
                {"food_id": "7001", "amount": 100, "unit_id": "147", "time": "2026-03-10 12:00\n"},
                InvalidDateError,
            ),
        ],
    )
    async def test_invalid_arguments_refused_before_any_request(self, monkeypatch, kwargs, exc):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        # `_no_network` fails the test if anything tries to hit urllib.
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_log_food(**kwargs)
        assert isinstance(exc_info.value.__cause__, exc)


class TestLogWorkoutTool:
    """Behaviour and payload shape for `health_log_workout`."""

    async def test_builds_exercise_body_with_millimetres_and_duration(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        captured = {}
        secret_uid = "777666555444"

        def fake_urlopen(req, timeout=30):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode())
            return _fake_http_response(
                {
                    "done": True,
                    "response": {"name": f"users/{secret_uid}/dataTypes/exercise/dataPoints/wrk-7"},
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        raw = await log_tools.health_log_workout(
            exercise_type="running",
            start="2026-03-10 07:00",
            duration_minutes=45,
            kcal=420,
            distance_km=7.5,
            notes="Easy morning loop",
        )
        reply = json.loads(raw)

        assert captured["url"].endswith("/users/me/dataTypes/exercise/dataPoints")
        assert captured["body"]["dataSource"] == {"recordingMethod": "MANUAL"}
        ex = captured["body"]["exercise"]
        assert ex["exerciseType"] == "RUNNING"
        assert ex["activeDuration"] == "2700s"
        assert ex["metricsSummary"] == {"caloriesKcal": 420, "distanceMillimeters": 7500000.0}
        assert ex["notes"] == "Easy morning loop"
        assert ex["interval"]["startUtcOffset"].endswith("s")
        assert ex["interval"]["endUtcOffset"].endswith("s")

        assert reply["data_type"] == "exercise"
        assert reply["entry_id"] == "wrk-7"
        assert reply["date"] == "2026-03-10"
        assert "live=True" in reply["note"]
        assert secret_uid not in raw

    async def test_minimal_workout_sends_empty_metrics_summary(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        captured = {}

        def fake_urlopen(req, timeout=30):
            captured["body"] = json.loads(req.data.decode())
            return _fake_http_response(
                {
                    "done": True,
                    "response": {"name": "users/1/dataTypes/exercise/dataPoints/wrk-8"},
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        await log_tools.health_log_workout(
            exercise_type="YOGA",
            start="2026-03-10 18:00",
            duration_minutes=30,
        )
        ex = captured["body"]["exercise"]
        assert ex["metricsSummary"] == {}
        assert "notes" not in ex

    @pytest.mark.parametrize(
        "kwargs,exc",
        [
            (
                {"exercise_type": "", "start": "2026-03-10 08:00", "duration_minutes": 30},
                InvalidEntryError,
            ),
            (
                {
                    "exercise_type": "EXERCISE_TYPE_UNSPECIFIED",
                    "start": "2026-03-10 08:00",
                    "duration_minutes": 30,
                },
                InvalidEntryError,
            ),
            (
                {"exercise_type": "bad type!", "start": "2026-03-10 08:00", "duration_minutes": 30},
                InvalidEntryError,
            ),
            (
                {"exercise_type": "RUNNING", "start": "2026-03-10 08:00", "duration_minutes": 0},
                InvalidEntryError,
            ),
            (
                {"exercise_type": "RUNNING", "start": "2026-03-10 08:00", "duration_minutes": -10},
                InvalidEntryError,
            ),
            (
                {
                    "exercise_type": "RUNNING",
                    "start": "2026-03-10 08:00",
                    "duration_minutes": 30,
                    "kcal": -5,
                },
                InvalidEntryError,
            ),
            (
                {
                    "exercise_type": "RUNNING",
                    "start": "2026-03-10 08:00",
                    "duration_minutes": 30,
                    "distance_km": -1,
                },
                InvalidEntryError,
            ),
            (
                {"exercise_type": "RUNNING", "start": "2026-03-99 08:00", "duration_minutes": 30},
                InvalidDateError,
            ),
        ],
    )
    async def test_invalid_arguments_refused_before_any_request(self, monkeypatch, kwargs, exc):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_log_workout(**kwargs)
        assert isinstance(exc_info.value.__cause__, exc)


class TestDeleteLoggedEntryTool:
    """Behaviour and validation for `health_delete_logged_entry`."""

    @pytest.mark.parametrize("data_type", ["nutrition-log", "exercise"])
    async def test_deletes_entry_by_short_id(self, monkeypatch, data_type):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        captured = {}

        def fake_urlopen(req, timeout=30):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode())
            return _fake_http_response(_deleted_reply(data_type, "abc-123"))

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        raw = await log_tools.health_delete_logged_entry(data_type=data_type, entry_id="abc-123")
        reply = json.loads(raw)

        assert captured["url"].endswith(f"/users/me/dataTypes/{data_type}/dataPoints:batchDelete")
        assert captured["body"] == {"names": [f"users/me/dataTypes/{data_type}/dataPoints/abc-123"]}
        assert reply["deleted"] is True
        assert reply["data_type"] == data_type
        assert reply["entry_id"] == "abc-123"
        assert "live=True" in reply["note"]

    @pytest.mark.parametrize(
        "data_type,entry_id",
        [
            ("sleep", "abc-123"),
            ("nutrition-log", "users/me/dataTypes/nutrition-log/dataPoints/abc-123"),
            ("exercise", "../other/abc"),
            ("exercise", ""),
            ("exercise", "id with spaces"),
        ],
    )
    async def test_rejects_bad_type_or_full_path_before_request(
        self, monkeypatch, data_type, entry_id
    ):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_delete_logged_entry(data_type=data_type, entry_id=entry_id)
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)


class TestWritePermissionsAndOffline:
    """Permission checks, offline refusals, and isolation from read sync."""

    async def test_refuses_when_write_flag_is_off(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", False)
        with pytest.raises(ToolError, match="GOOGLE_HEALTH_MCP_WRITE=1") as exc_info:
            await log_tools.health_log_food(food_id="7001", amount=100, unit_id="147")
        assert isinstance(exc_info.value.__cause__, WriteNotGranted)

    async def test_refuses_when_nutrition_write_scope_is_missing(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        with pytest.raises(ToolError, match="nutrition.writeonly") as exc_info:
            await log_tools.health_log_food(food_id="7001", amount=100, unit_id="147")
        assert isinstance(exc_info.value.__cause__, WriteNotGranted)

    async def test_refuses_when_activity_write_scope_is_missing(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES + f" {config.GOOGLE_SCOPE_PREFIX}nutrition.writeonly")
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        with pytest.raises(ToolError, match="activity_and_fitness.writeonly") as exc_info:
            await log_tools.health_log_workout(
                exercise_type="RUNNING", start="2026-03-10 08:00", duration_minutes=30
            )
        assert isinstance(exc_info.value.__cause__, WriteNotGranted)

    async def test_unknown_token_scope_still_attempts_request(self, monkeypatch):
        """A token without a recorded scope string is treated as unknown, matching read sync."""
        _write_creds(scope=None)
        monkeypatch.setattr(config, "WRITE_ENABLED", True)

        def fake_urlopen(req, timeout=30):
            if "/dataTypes/food/dataPoints/7001" in req.full_url:
                return _fake_http_response(_fake_catalog_food_point("7001", "Fictional Apple"))
            return _fake_http_response(
                {
                    "done": True,
                    "response": {"name": "users/1/dataTypes/nutrition-log/dataPoints/ok-1"},
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        reply = json.loads(
            await log_tools.health_log_food(food_id="7001", amount=100, unit_id="147")
        )
        assert reply["entry_id"] == "ok-1"

    async def test_offline_mode_answers_cleanly_without_touching_tokens(self, monkeypatch):
        monkeypatch.setattr(config, "OFFLINE_MODE", True)
        monkeypatch.setattr(config, "WRITE_ENABLED", True)

        reply = json.loads(
            await log_tools.health_log_food(food_id="7001", amount=100, unit_id="147")
        )
        assert reply["offline_mode"] is True
        assert "Offline mode" in reply["error"]

    def test_missing_write_scopes_never_causes_read_sync_to_skip(self, monkeypatch):
        """Read sync must still fetch nutrition and exercises when only read scopes are held."""
        _write_creds(scope=_READ_SCOPES)
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        called = []

        monkeypatch.setattr(
            sync_tools,
            "GOOGLE_SYNC_HANDLERS",
            {
                "food_log": lambda conn, s, e: (called.append("food_log"), 0)[1],
                "exercises": lambda conn, s, e: (called.append("exercises"), 0)[1],
            },
        )
        monkeypatch.setattr(helpers, "GOOGLE_CLIENT_PATH", config.GOOGLE_CLIENT_PATH)
        monkeypatch.setattr(helpers, "GOOGLE_TOKENS_PATH", config.GOOGLE_TOKENS_PATH)

        results = sync_tools.run_sync(["food_log", "exercises"], days=1)
        assert results["food_log"]["status"] == "ok"
        assert results["exercises"]["status"] == "ok"
        assert called == ["food_log", "exercises"]


class TestAuthAndDoctorWithWriteMode:
    """Consent URL and `doctor` diagnostics when write mode is off vs on."""

    def test_auth_url_includes_write_scopes_only_when_enabled(self, monkeypatch):
        monkeypatch.setattr(config, "WRITE_ENABLED", False)
        url_off = auth._google_auth_url("challenge", "client-id")
        assert "writeonly" not in url_off

        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        url_on = auth._google_auth_url("challenge", "client-id")
        assert "nutrition.writeonly" in url_on
        assert "activity_and_fitness.writeonly" in url_on

    def test_doctor_emits_no_write_findings_when_off(self):
        assert doctor.check_write_authorisation() == []
        env_findings = doctor.check_environment()
        assert not any(f.name == "write mode" for f in env_findings)

    def test_doctor_warns_on_unrecognised_write_env_var(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_HEALTH_MCP_WRITE", "ture")
        findings = doctor.check_environment()
        assert any(f.name == "write mode" and f.severity == doctor.WARN for f in findings)

    def test_doctor_warns_when_write_and_offline_both_on(self, monkeypatch):
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        monkeypatch.setattr(config, "OFFLINE_MODE", True)
        findings = doctor.check_environment()
        assert any(f.name == "write mode" and f.severity == doctor.WARN for f in findings)
        assert doctor.check_write_authorisation() == []

    def test_doctor_warns_when_write_scopes_missing(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        (finding,) = doctor.check_write_authorisation()
        assert finding.severity == doctor.WARN
        assert "nutrition" in finding.detail
        assert "activity_and_fitness" in finding.detail
        assert "GOOGLE_HEALTH_MCP_WRITE=1 google-health-mcp auth" in finding.fix

    def test_doctor_ok_when_all_write_scopes_granted(self, monkeypatch):
        _write_creds(scope=_ALL_SCOPES)
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        (finding,) = doctor.check_write_authorisation()
        assert finding.severity == doctor.OK


class TestWriteToolWireContract:
    """Registered wire schemas and server-side Literal validation in a fresh server."""

    def test_schemas_declare_enums_and_no_output_schema_and_refuse_bad_values(self):
        script = """
import asyncio, json
import google_health_mcp.cli
from google_health_mcp.mcp_instance import mcp

async def main():
    tools = {t.name: t for t in await mcp.list_tools()}
    names = [
        "health_search_foods",
        "health_log_food",
        "health_log_workout",
        "health_delete_logged_entry",
    ]
    out = {}
    for name in names:
        t = tools[name]
        out[name] = {
            "output_schema": t.output_schema,
            "properties": t.input_schema.get("properties", {}),
            "required": t.input_schema.get("required", []),
        }
    for key, tool_name, args in (
        (
            "bad_meal_error",
            "health_log_food",
            {"food_id": "7001", "amount": 100, "unit_id": "147", "meal_type": "BRUNCH"},
        ),
        ("bad_del_error", "health_delete_logged_entry", {"data_type": "sleep", "entry_id": "x1"}),
    ):
        try:
            await mcp.call_tool(tool_name, args)
            out[key] = False
        except Exception as e:
            out[key] = True
            out[f"{key}_msg"] = str(e)
    print(json.dumps(out))

asyncio.run(main())
"""
        env = {**os.environ, "GOOGLE_HEALTH_MCP_WRITE": "1"}
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)

        for name in (
            "health_search_foods",
            "health_log_food",
            "health_log_workout",
            "health_delete_logged_entry",
        ):
            assert data[name]["output_schema"] is None

        food_props = set(data["health_log_food"]["properties"])
        assert food_props == {"food_id", "amount", "unit_id", "meal_type", "time"}
        assert set(data["health_log_food"]["required"]) == {"food_id", "amount", "unit_id"}

        meal_prop = data["health_log_food"]["properties"]["meal_type"]
        meal_enums = set(meal_prop.get("enum", []))
        for branch in meal_prop.get("anyOf", []):
            meal_enums.update(branch.get("enum", []))
        assert meal_enums == set(get_args(log_tools.MealType))

        dt_prop = data["health_delete_logged_entry"]["properties"]["data_type"]
        assert set(dt_prop["enum"]) == set(get_args(log_tools.WritableDataType))

        assert data["bad_meal_error"] is True
        assert data["bad_del_error"] is True


class TestTheTimesSentToGoogle:
    """Exact instants, in a zone where local and UTC differ, so a wrong conversion fails."""

    async def test_a_food_time_is_converted_from_local_to_utc(self, monkeypatch, utc_plus_one):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []

        def fake_urlopen(req, timeout=30):
            if "/dataTypes/food/dataPoints/7001" in req.full_url:
                return _fake_http_response(_fake_catalog_food_point("7001"))
            calls.append(json.loads(req.data.decode()))
            return _fake_http_response(
                {"done": True, "response": {"name": "users/1/dataTypes/nutrition-log/dataPoints/f"}}
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        await log_tools.health_log_food(
            food_id="7001", amount=80, unit_id="147", time="2026-03-10 10:00"
        )
        (body,) = calls
        assert body["nutritionLog"]["interval"] == {
            "startTime": "2026-03-10T09:00:00Z",
            "startUtcOffset": "3600s",
            "endTime": "2026-03-10T09:00:01Z",
            "endUtcOffset": "3600s",
        }

    async def test_a_workout_ends_its_duration_after_it_starts(self, monkeypatch, utc_plus_one):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            _urlopen_counting(
                calls,
                {"done": True, "response": {"name": "users/1/dataTypes/exercise/dataPoints/w"}},
            ),
        )
        await log_tools.health_log_workout(
            exercise_type="RUNNING", start="2026-03-10 07:00", duration_minutes=45
        )
        ((_, body),) = calls
        assert body["exercise"]["interval"] == {
            "startTime": "2026-03-10T06:00:00Z",
            "startUtcOffset": "3600s",
            "endTime": "2026-03-10T06:45:00Z",
            "endUtcOffset": "3600s",
        }
        assert body["exercise"]["activeDuration"] == "2700s"


class TestSanityLimits:
    """Typos and invented values are refused before any request, naming the limit."""

    @pytest.mark.parametrize(
        "kwargs,said",
        [
            ({"duration_minutes": 1441}, "at most 1,440"),
            ({"duration_minutes": 45 * 60}, "at most 1,440"),
            ({"kcal": 10_001}, "kcal must be at most 10,000"),
            ({"distance_km": 500.5}, "distance_km must be at most 500"),
            ({"start": "2062-03-10 07:00"}, "cannot be in the future"),
            ({"start": "2026-03-15 11:30", "duration_minutes": 60}, "must have ended by now"),
            ({"start": "2025-03-10 07:00"}, "more than 30 days ago"),
        ],
    )
    async def test_a_workout_out_of_bounds_is_refused(self, monkeypatch, kwargs, said):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        args = {
            "exercise_type": "RUNNING",
            "start": "2026-03-10 07:00",
            "duration_minutes": 30,
            **kwargs,
        }
        with pytest.raises(ToolError, match=said) as exc_info:
            await log_tools.health_log_workout(**args)
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)

    @pytest.mark.parametrize(
        "kwargs,said",
        [
            ({"amount": 5_001}, "amount must be at most 5,000"),
            ({"time": "2026-03-15 12:06"}, "cannot be in the future"),
            ({"time": "2026-02-01 08:00"}, "more than 30 days ago"),
        ],
    )
    async def test_a_food_entry_out_of_bounds_is_refused(self, monkeypatch, kwargs, said):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        args = {"food_id": "7001", "amount": 80, "unit_id": "147", **kwargs}
        with pytest.raises(ToolError, match=said) as exc_info:
            await log_tools.health_log_food(**args)
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)

    @pytest.mark.parametrize(
        "start,end,ok",
        [
            (_NOW + timedelta(minutes=5), _NOW + timedelta(minutes=5), True),
            (_NOW, _NOW + timedelta(minutes=5, seconds=1), False),
            (_NOW + timedelta(minutes=5, seconds=1), _NOW + timedelta(minutes=6), False),
            (_NOW - timedelta(days=30), _NOW - timedelta(days=30), True),
            (_NOW - timedelta(days=30, seconds=1), _NOW - timedelta(days=29), False),
        ],
    )
    def test_the_interval_boundaries(self, start, end, ok):
        if ok:
            log_tools._check_interval(start, end, _NOW)
        else:
            with pytest.raises(InvalidEntryError):
                log_tools._check_interval(start, end, _NOW)

    def test_the_boundaries_compare_instants_not_wall_clocks(self):
        """The same instant written in UTC is neither future nor past."""
        same = _NOW.astimezone(timezone.utc)
        log_tools._check_interval(same, same + timedelta(minutes=5), _NOW)


class TestDeleteIsGated:
    """Every refusal happens before a request is sent."""

    @pytest.mark.parametrize(
        "write_enabled,scope,data_type,said",
        [
            (False, _ALL_SCOPES, "exercise", "GOOGLE_HEALTH_MCP_WRITE=1"),
            (True, _READ_SCOPES, "nutrition-log", "nutrition.writeonly"),
            (
                True,
                f"{_READ_SCOPES} {config.GOOGLE_SCOPE_PREFIX}nutrition.writeonly",
                "exercise",
                "activity_and_fitness.writeonly",
            ),
        ],
    )
    async def test_delete_is_refused_without_permission(
        self, monkeypatch, write_enabled, scope, data_type, said
    ):
        _write_creds(scope=scope)
        monkeypatch.setattr(config, "WRITE_ENABLED", write_enabled)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting(calls, {"done": True}))
        with pytest.raises(ToolError, match=said) as exc_info:
            await log_tools.health_delete_logged_entry(data_type=data_type, entry_id="abc-123")
        assert isinstance(exc_info.value.__cause__, WriteNotGranted)
        assert calls == []

    async def test_delete_in_offline_mode_sends_nothing(self, monkeypatch):
        monkeypatch.setattr(config, "OFFLINE_MODE", True)
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting(calls, {"done": True}))
        reply = json.loads(
            await log_tools.health_delete_logged_entry(data_type="exercise", entry_id="abc-123")
        )
        assert reply["offline_mode"] is True
        assert "deleted" not in reply
        assert calls == []

    @pytest.mark.parametrize(
        "entry_id", ["a/b", "..", "abc?x=1", "users/4242/dataTypes/exercise/dataPoints/w"]
    )
    async def test_an_id_that_is_not_a_short_id_sends_nothing(self, monkeypatch, entry_id):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting(calls, {"done": True}))
        with pytest.raises(ToolError, match="entry_id field") as exc_info:
            await log_tools.health_delete_logged_entry(data_type="exercise", entry_id=entry_id)
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)
        assert "4242" not in str(exc_info.value)
        assert calls == []


#: Planted in every failing answer: none of it may reach a message.
_SENTINEL_BODY = {
    "error": {
        "code": 404,
        "message": "SENTINEL-7f3a users/4242/dataTypes/exercise/dataPoints/w",
        "status": "NOT_FOUND",
    }
}


class TestAFailedDeleteIsNeverASuccess:
    """Each way a delete can fail raises, says what happened, and carries nothing from Google."""

    @pytest.mark.parametrize(
        "answer,expected",
        [
            (_fake_http_error(404, _SENTINEL_BODY), "API error 404 for exercise batchDelete"),
            (_fake_http_error(400, _SENTINEL_BODY), None),
            (
                _fake_http_error(500, _SENTINEL_BODY),
                f"API error 500 for exercise batchDelete. {_uncertain('deleted')}",
            ),
            (
                _fake_http_error(504, _SENTINEL_BODY),
                f"Google timed out serving the request. {_uncertain('deleted')}",
            ),
            (
                urllib.error.URLError("SENTINEL-7f3a"),
                f"Network error. Check your connection. {_uncertain('deleted')}",
            ),
            (
                {"done": True, "error": _SENTINEL_BODY["error"]},
                f"Operation failed for exercise batchDelete. {_uncertain('deleted')}",
            ),
            (
                {"done": False, "name": "operations/SENTINEL-7f3a"},
                f"Google did not confirm the exercise batchDelete. {_uncertain('deleted')}",
            ),
            # Neither of these is a confirmation.
            ({}, f"Google did not confirm the exercise batchDelete. {_uncertain('deleted')}"),
            (
                {"response": _deleted_reply("exercise", "w")["response"]},
                f"Google did not confirm the exercise batchDelete. {_uncertain('deleted')}",
            ),
            # Done, but the reply lists some other point, or none readable.
            (
                _deleted_reply("exercise", "other-SENTINEL"),
                f"Google's reply to exercise batchDelete did not list the entry. "
                f"{_uncertain('deleted')}",
            ),
            (
                {"done": True, "response": {"dataPoints": "SENTINEL"}},
                "Google returned an unexpected response shape for exercise batchDelete. "
                + _uncertain("deleted"),
            ),
            (
                {"done": True, "response": "SENTINEL"},
                "Google returned an unexpected response shape for exercise batchDelete. "
                + _uncertain("deleted"),
            ),
        ],
    )
    async def test_it_raises_with_a_fixed_message(self, monkeypatch, answer, expected):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting(calls, answer))
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_delete_logged_entry(data_type="exercise", entry_id="w")
        cause = exc_info.value.__cause__
        if expected is not None:
            assert str(cause) == expected
        else:
            assert isinstance(cause, RejectedEntry)
        said = str(exc_info.value)
        assert "SENTINEL" not in said
        assert "4242" not in said
        assert 'deleted": true' not in said
        assert len(calls) == 1

    async def test_a_403_is_reported_as_a_refusal(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            _urlopen_counting(calls, _fake_http_error(403, _SENTINEL_BODY)),
        )
        with pytest.raises(ToolError, match="Google refused the request") as exc_info:
            await log_tools.health_delete_logged_entry(data_type="exercise", entry_id="w")
        # Lower-cased, as the classifier reads it.
        assert "sentinel" not in str(exc_info.value).lower()
        assert len(calls) == 1

    async def test_a_create_says_recorded_and_names_the_read_that_settles_it(self, monkeypatch):
        """The delete wording is the delete's alone, and the date is the entry's own."""
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        monkeypatch.setattr(
            urllib.request, "urlopen", _urlopen_counting([], _fake_http_error(500, _SENTINEL_BODY))
        )
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_log_workout(
                exercise_type="RUNNING", start="2026-03-10 07:00", duration_minutes=30
            )
        assert str(exc_info.value.__cause__) == (
            "API error 500 for exercise create. The entry may or may not have been recorded. "
            "Before trying again, call health_get_exercises with start_date and end_date "
            "2026-03-10 and live=True (on a day that holds imported workouts it will not "
            "appear there: look in the Google Health app instead)."
        )

    async def test_a_delete_of_an_entry_that_is_gone_is_not_found(self, monkeypatch):
        """Measured: Google answers a second delete of the same id with a bare done."""
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting([], {"done": True}))
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_delete_logged_entry(data_type="exercise", entry_id="w")
        assert isinstance(exc_info.value.__cause__, EntryNotFound)
        assert str(exc_info.value.__cause__) == (
            "Google deleted nothing for exercise batchDelete: no entry with that entry_id "
            "that this app created exists. It may already have been deleted."
        )


class TestTheSearchFilter:
    """The query reaches Google as one string literal, and nothing unrelated comes back."""

    @pytest.mark.parametrize(
        "query,literal",
        [
            ('Oats "Gold"', '"Oats \\"Gold\\""'),
            ("oats\\", '"oats\\\\"'),
            ('oats" OR food.display_name = "x', '"oats\\" OR food.display_name = \\"x"'),
        ],
    )
    def test_the_query_is_one_escaped_literal(self, query, literal):
        assert api._food_name_filter(query) == f"food.display_name = {literal}"

    async def test_a_query_too_long_is_refused_before_any_request(self):
        _write_creds(scope=_READ_SCOPES)
        with pytest.raises(ToolError, match="at most 100") as exc_info:
            await log_tools.health_search_foods(query="o" * 101)
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)

    async def test_every_food_google_sends_is_passed_on(self, monkeypatch):
        """No word match of our own: it would drop "Jamón" for "jamon"."""
        _write_creds(scope=_READ_SCOPES)
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=30: _fake_http_response(
                {
                    "dataPoints": [
                        _fake_catalog_food_point("1", "Jamón Fictional"),
                        _fake_catalog_food_point("2", "Fictional Plum Jam"),
                    ]
                }
            ),
        )
        reply = json.loads(await log_tools.health_search_foods(query="jamon"))
        assert [f["food_id"] for f in reply["foods"]] == ["1", "2"]

    async def test_an_empty_page_with_a_token_is_not_an_empty_answer(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        calls = []
        pages = [
            {"dataPoints": [], "nextPageToken": "t1"},
            {"nextPageToken": "t2"},
            {"dataPoints": [_fake_catalog_food_point("9", "Fictional Oats")]},
        ]

        def fake_urlopen(req, timeout=30):
            calls.append(req.full_url)
            return _fake_http_response(pages[len(calls) - 1])

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        reply = json.loads(await log_tools.health_search_foods(query="oats"))
        assert [f["food_id"] for f in reply["foods"]] == ["9"]
        assert "pageToken" not in calls[0]
        assert "pageToken=t1" in calls[1] and "pageToken=t2" in calls[2]
        # The token is replayed with the same filter, as Google requires.
        assert all("filter=food.display_name+%3D+%22oats%22" in u for u in calls)

    async def test_the_page_walk_is_bounded(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        calls = []
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            _urlopen_counting(calls, {"dataPoints": [], "nextPageToken": "again"}),
        )
        reply = json.loads(await log_tools.health_search_foods(query="oats"))
        assert reply["count"] == 0
        assert len(calls) == 5

    async def test_a_refused_filter_says_so_and_nothing_more(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)

        def refuse(req, timeout=30):
            raise _fake_http_error(400, _SENTINEL_BODY)

        monkeypatch.setattr(urllib.request, "urlopen", refuse)
        with pytest.raises(ToolError) as exc_info:
            await log_tools.health_search_foods(query="oats")
        assert str(exc_info.value.__cause__) == (
            "API error 400 for food list: Google refused the food name filter, "
            "so catalog search is unavailable."
        )
        assert "SENTINEL" not in str(exc_info.value)


def test_the_write_gate_covers_exactly_these_tools():
    """Registration of this set is pinned both ways in test_seams; this pins the set itself."""
    assert {fn.__name__ for fn in log_tools._WRITE_TOOLS} == {
        "health_search_foods",
        "health_log_food",
        "health_log_workout",
        "health_delete_logged_entry",
    }


class TestTheDetailsOfEachRequest:
    """Seconds, limits, parameter names, ids and retries."""

    async def test_seconds_in_a_local_time_are_kept(self, monkeypatch, utc_plus_one):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            _urlopen_counting(
                calls,
                {"done": True, "response": {"name": "users/1/dataTypes/exercise/dataPoints/w"}},
            ),
        )
        await log_tools.health_log_workout(
            exercise_type="RUNNING", start="2026-03-10 07:00:30", duration_minutes=1
        )
        ((_, body),) = calls
        assert body["exercise"]["interval"]["startTime"] == "2026-03-10T06:00:30Z"
        assert body["exercise"]["interval"]["endTime"] == "2026-03-10T06:01:30Z"

    async def test_each_limit_itself_and_zero_are_accepted(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            _urlopen_counting(
                calls,
                {"done": True, "response": {"name": "users/1/dataTypes/exercise/dataPoints/w"}},
            ),
        )
        for kcal, distance in ((0, 0), (log_tools.MAX_WORKOUT_KCAL, 500)):
            await log_tools.health_log_workout(
                exercise_type="RUNNING",
                start="2026-03-14 07:00",
                duration_minutes=log_tools.MAX_WORKOUT_MINUTES,
                kcal=kcal,
                distance_km=distance,
            )
        assert [c[1]["exercise"]["metricsSummary"] for c in calls] == [
            {"caloriesKcal": 0, "distanceMillimeters": 0},
            {"caloriesKcal": 10_000, "distanceMillimeters": 500_000_000},
        ]

    async def test_the_search_sends_the_filter_and_page_size_by_their_names(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting(calls, {}))
        await log_tools.health_search_foods(query="oats")
        ((url, _),) = calls
        assert "filter=food.display_name+%3D+%22oats%22" in url
        assert "pageSize=10" in url

    def test_the_client_refuses_a_delete_id_that_is_a_path(self):
        """A second guard below the tool's own, so a path never reaches a URL."""
        for bad in ("a/b", "", "..", 7):
            with pytest.raises(ValueError):
                api.delete_google_data_point("exercise", bad)
        with pytest.raises(ValueError):
            api.delete_google_data_point("sleep", "abc")

    def test_a_catalog_lookup_is_a_read_and_is_retried(self, monkeypatch):
        _write_creds(scope=_READ_SCOPES)
        monkeypatch.setattr(api.time, "sleep", lambda s: None)
        answers = [_fake_http_error(503), _fake_http_response(_fake_catalog_food_point("7001"))]
        urls = []

        def fake_urlopen(req, timeout=30):
            urls.append(req.full_url)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        assert api.get_google_food("7001")["food_id"] == "7001"
        assert len(urls) == 2
        with pytest.raises(ValueError):
            api.get_google_food("../7001")

    def test_a_private_food_is_normalised_with_its_language_and_default_serving_first(self):
        point = _fake_catalog_food_point("7001", "Fictional Porridge")
        food = point["food"]
        food["accessLevel"] = "FOOD_ACCESS_LEVEL_PRIVATE"
        food["defaultServing"]["foodMeasurementUnit"] = (
            "users/1/dataTypes/food-measurement-unit/dataPoints/88"
        )
        food["defaultServing"]["foodMeasurementUnitDisplayName"] = "bowl"
        food["servings"] = [
            "not a serving",
            {"amount": 1},
            *food["servings"],
            food["servings"][0],
        ]
        item = api._normalize_food_point(point)
        assert item["access_level"] == "private"
        assert item["language"] == "en_GB"
        assert [s["unit_id"] for s in item["servings"]] == ["88", "147", "304"]
        assert item["servings"][0]["unit"] == "bowl"
        public = api._normalize_food_point(_fake_catalog_food_point("7002"))
        assert public["access_level"] == "public"
        assert api._normalize_food_point({"name": point["name"]}) is None
        assert api._normalize_food_point({"food": food}) is None


@contextlib.contextmanager
def _in_zone(name: str):
    """Run in a named zone, restoring the process zone afterwards."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available on this platform")
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


class TestEveryOffsetIsSentAsItIs:
    """West of UTC the offset is negative and the UTC date can be the next day."""

    @pytest.mark.parametrize(
        "zone,start,start_utc,end_utc,offset",
        [
            # POSIX sign: Etc/GMT+8 is UTC-8.
            (
                "Etc/GMT+8",
                "2026-03-10 23:30",
                "2026-03-11T07:30:00Z",
                "2026-03-11T08:30:00Z",
                "-28800s",
            ),
            (
                "Asia/Kolkata",
                "2026-03-10 10:00",
                "2026-03-10T04:30:00Z",
                "2026-03-10T05:30:00Z",
                "19800s",
            ),
            (
                "Etc/GMT-1",
                "2026-03-10 00:30",
                "2026-03-09T23:30:00Z",
                "2026-03-10T00:30:00Z",
                "3600s",
            ),
        ],
    )
    async def test_a_workout_in_each_zone(
        self, monkeypatch, zone, start, start_utc, end_utc, offset
    ):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            _urlopen_counting(
                calls,
                {"done": True, "response": {"name": "users/1/dataTypes/exercise/dataPoints/w"}},
            ),
        )
        with _in_zone(zone):
            reply = json.loads(
                await log_tools.health_log_workout(
                    exercise_type="RUNNING", start=start, duration_minutes=60
                )
            )
        ((_, body),) = calls
        assert body["exercise"]["interval"] == {
            "startTime": start_utc,
            "startUtcOffset": offset,
            "endTime": end_utc,
            "endUtcOffset": offset,
        }
        # The date is the local one, which is what the read tools file it under.
        assert reply["date"] == start[:10]
        assert reply["note"] == (
            "The local cache was not changed, and a sync fetches only the last few days. "
            f"To see this workout, call health_get_exercises with start_date and end_date "
            f"{start[:10]} and live=True (on a day that holds imported workouts it will not "
            "appear there: look in the Google Health app instead)."
        )


class TestTheServingSent:
    """The amount reaches Google as given, in a unit the food has."""

    async def test_one_and_a_half_servings_are_sent_as_one_and_a_half(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []

        def fake_urlopen(req, timeout=30):
            if "/dataTypes/food/dataPoints/7001" in req.full_url:
                return _fake_http_response(_fake_catalog_food_point("7001"))
            calls.append(json.loads(req.data.decode()))
            return _fake_http_response(
                {"done": True, "response": {"name": "users/1/dataTypes/nutrition-log/dataPoints/f"}}
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        reply = json.loads(
            await log_tools.health_log_food(
                food_id="7001", amount=1.5, unit_id="304", time="2026-03-10 08:00"
            )
        )
        (body,) = calls
        assert body["nutritionLog"]["serving"]["amount"] == 1.5
        assert reply["serving"]["amount"] == 1.5
        assert reply["note"] == (
            "The local cache was not changed, and a sync fetches only the last few days. "
            "To see this entry, call health_get_food_log with start_date and end_date "
            "2026-03-10, include_entries=True and live=True."
        )

    async def test_a_food_with_no_serving_units_is_refused(self, monkeypatch):
        """With nothing to check unit_id against, any unit would have passed."""
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        point = _fake_catalog_food_point("7001")
        del point["food"]["servings"]
        del point["food"]["defaultServing"]
        calls = []

        def fake_urlopen(req, timeout=30):
            calls.append(req.full_url)
            return _fake_http_response(point)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(ToolError, match="lists no serving units") as exc_info:
            await log_tools.health_log_food(food_id="7001", amount=1, unit_id="999")
        assert isinstance(exc_info.value.__cause__, InvalidEntryError)
        assert len(calls) == 1  # The catalog lookup, and no write.


#: The real clock, taken before `_fixed_clock` replaces it.
_REAL_NOW = log_tools._now_local

_CREATED_WORKOUT = {"done": True, "response": {"name": "users/1/dataTypes/exercise/dataPoints/w"}}


def _food_posts(monkeypatch) -> list:
    """Answer the catalog lookup and the create, returning the bodies posted."""
    posted = []

    def fake_urlopen(req, timeout=30):
        if "/dataTypes/food/dataPoints/" in req.full_url:
            return _fake_http_response(_fake_catalog_food_point("7001"))
        posted.append(json.loads(req.data.decode()))
        return _fake_http_response(
            {"done": True, "response": {"name": "users/1/dataTypes/nutrition-log/dataPoints/f"}}
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return posted


class TestLocalTimeAsThePersonLivesIt:
    """The clock itself, a change of offset, and an entry near midnight."""

    def test_now_is_this_moment_in_the_local_zone(self):
        with _in_zone("Etc/GMT+8"):
            now = _REAL_NOW()
        assert now.utcoffset() == timedelta(hours=-8)
        assert abs(now - datetime.now(timezone.utc)) < timedelta(minutes=1)

    async def test_a_workout_across_a_clock_change_keeps_its_length(self, monkeypatch):
        """Each end carries its own offset, and neither takes today's."""
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting(calls, _CREATED_WORKOUT))
        with _in_zone("America/Los_Angeles"):  # Clocks went forward at 02:00 on 2026-03-08.
            await log_tools.health_log_workout("HIKING", "2026-03-07 23:30", 240)
        ((_, body),) = calls
        assert body["exercise"]["interval"] == {
            "startTime": "2026-03-08T07:30:00Z",
            "startUtcOffset": "-28800s",
            "endTime": "2026-03-08T11:30:00Z",
            "endUtcOffset": "-25200s",
        }

    async def test_a_late_meal_is_dated_by_the_local_day(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        _food_posts(monkeypatch)
        with _in_zone("Etc/GMT+8"):  # Already the 11th in UTC.
            reply = json.loads(
                await log_tools.health_log_food("7001", 80, "147", time="2026-03-10 23:30")
            )
        assert reply["date"] == "2026-03-10"
        assert "end_date 2026-03-10," in reply["note"]


class TestAnUnknownResultIsNeverAPlainFailure:
    """Whatever may have been saved says so, once, and is not sent again."""

    @pytest.mark.parametrize(
        "answer",
        [
            _fake_http_error(504),
            _fake_http_error(408),
            _fake_http_error(499),
            _fake_http_error(524),
            http.client.IncompleteRead(b""),
            OSError("connection reset"),
            {"done": True, "error": {"code": 4}},
            {**_CREATED_WORKOUT, "done": "false"},
        ],
        ids=[
            "504",
            "408",
            "499",
            "524",
            "cut off",
            "network",
            "operation deadline",
            "done as text",
        ],
    )
    def test_a_create_warns_and_is_sent_once(self, monkeypatch, answer):
        _write_creds()
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting(calls, answer))
        with pytest.raises(api.HealthAPIError) as exc_info:
            api.create_google_data_point("exercise", {"exercise": {}})
        assert str(exc_info.value).endswith(_uncertain("recorded"))
        assert len(calls) == 1

    def test_an_empty_error_field_is_no_error(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(
            urllib.request, "urlopen", _urlopen_counting([], {**_CREATED_WORKOUT, "error": None})
        )
        assert api.create_google_data_point("exercise", {"exercise": {}}) == "w"

    async def test_an_unknown_meal_names_its_own_date(self, monkeypatch):
        _write_creds()
        monkeypatch.setattr(config, "WRITE_ENABLED", True)

        def fake_urlopen(req, timeout=30):
            if "/dataTypes/food/dataPoints/" in req.full_url:
                return _fake_http_response(_fake_catalog_food_point("7001"))
            raise OSError("connection reset")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(ToolError, match="may or may not have been recorded") as exc_info:
            await log_tools.health_log_food("7001", 80, "147", time="2026-03-01 08:00")
        assert (
            "call health_get_food_log with start_date and end_date 2026-03-01, "
            "include_entries=True and live=True." in str(exc_info.value)
        )

    @pytest.mark.parametrize(
        "points",
        [
            _deleted_reply("exercise", "9123")["response"]["dataPoints"],
            _deleted_reply("exercise", "1234")["response"]["dataPoints"],
            _deleted_reply("nutrition-log", "123")["response"]["dataPoints"],
            [],
            ["123"],
            None,
        ],
        ids=["ends alike", "starts alike", "another type", "empty", "not a point", "absent"],
    )
    def test_a_delete_that_lists_only_a_near_miss_is_unknown(self, monkeypatch, points):
        _write_creds()
        response = {} if points is None else {"dataPoints": points}
        monkeypatch.setattr(
            urllib.request, "urlopen", _urlopen_counting([], {"done": True, "response": response})
        )
        with pytest.raises(api.HealthAPIError) as exc_info:
            api.delete_google_data_point("exercise", "123")
        assert str(exc_info.value).endswith(_uncertain("deleted"))


class TestWhatAWriteNeedsAndLeavesBehind:
    """One permission is enough for its own type, and nothing of an entry is logged."""

    async def test_the_nutrition_scope_alone_logs_food(self, monkeypatch):
        _write_creds(scope=f"{_READ_SCOPES} {config.GOOGLE_SCOPE_PREFIX}nutrition.writeonly")
        monkeypatch.setattr(config, "WRITE_ENABLED", True)
        posted = _food_posts(monkeypatch)
        await log_tools.health_log_food("7001", 80, "147", time="2026-03-10 08:00")
        assert len(posted) == 1

    def test_nothing_sent_or_answered_reaches_the_log(self, monkeypatch, caplog):
        _write_creds()
        caplog.set_level(logging.DEBUG)
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting([], _CREATED_WORKOUT))
        api.create_google_data_point("exercise", {"exercise": {"notes": "SENTINEL"}})
        assert "SENTINEL" not in caplog.text
        assert "users/1" not in caplog.text

    def test_with_writing_off_no_tool_names_a_write_tool(self):
        """A read-only install must not be told to call a tool it does not have."""
        script = (
            "import asyncio, json, google_health_mcp.cli\n"
            "from google_health_mcp.mcp_instance import mcp\n"
            "tools = asyncio.run(mcp.list_tools())\n"
            "print(json.dumps([t.name + ' ' + t.description for t in tools]))"
        )
        env = {k: v for k, v in os.environ.items() if k != "GOOGLE_HEALTH_MCP_WRITE"}
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, env=env
        )
        assert result.returncode == 0, result.stderr
        assert "health_get_food_log" in result.stdout
        for tool in log_tools._WRITE_TOOLS:
            assert tool.__name__ not in result.stdout


class TestSigningInAgainKeepsWriting:
    """`auth` is usually run in a shell that does not carry GOOGLE_HEALTH_MCP_WRITE."""

    @pytest.mark.parametrize(
        "scope,asked",
        [
            (_ALL_SCOPES, True),
            (f"{_READ_SCOPES} {config.GOOGLE_SCOPE_PREFIX}nutrition.writeonly", True),
            (_READ_SCOPES, False),
            (None, False),
        ],
        ids=["both held", "one held", "reads only", "not recorded"],
    )
    def test_a_grant_that_can_write_is_asked_for_again(self, monkeypatch, scope, asked):
        _write_creds(scope=scope)
        url = auth._google_auth_url("challenge", "client-id")
        assert ("nutrition.writeonly" in url) is asked
        assert ("activity_and_fitness.writeonly" in url) is asked

    @pytest.mark.parametrize(
        "scope,enabled,told",
        [(_ALL_SCOPES, False, True), (_ALL_SCOPES, True, False), (_READ_SCOPES, False, False)],
        ids=["kept", "writing on", "reads only"],
    )
    def test_it_says_when_it_asks_to_write_unprompted(
        self, monkeypatch, capsys, scope, enabled, told
    ):
        _write_creds(scope=scope)
        monkeypatch.setattr(config, "WRITE_ENABLED", enabled)
        monkeypatch.setattr(auth, "_CallbackServer", lambda *_args: MagicMock())
        monkeypatch.setattr(auth.webbrowser, "open", lambda _url: True)
        with pytest.raises(SystemExit):
            auth.setup_google_auth()
        assert ("run: GOOGLE_HEALTH_MCP_WRITE=0 " in capsys.readouterr().out) is told

    @pytest.mark.parametrize(
        "value,declined", [("0", True), ("off", True), ("", False), ("flase", False)]
    )
    def test_only_an_explicit_no_gives_the_write_scopes_up(self, value, declined):
        """In a fresh process, since the variable is read at import."""
        _write_creds(scope=_ALL_SCOPES)
        script = (
            "from google_health_mcp import auth\n"
            "print('writeonly' in auth._google_auth_url('challenge', 'client-id'))"
        )
        env = {
            **os.environ,
            "GOOGLE_HEALTH_MCP_WRITE": value,
            "GOOGLE_HEALTH_MCP_CONFIG_DIR": str(config.GOOGLE_TOKENS_PATH.parent),
        }
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, env=env
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(not declined)

    @pytest.mark.parametrize("scope,can_write", [(_ALL_SCOPES, True), (_READ_SCOPES, False)])
    def test_the_command_to_register_matches_what_was_granted(
        self, monkeypatch, capsys, scope, can_write
    ):
        monkeypatch.setattr(config, "WRITE_ENABLED", not can_write)
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_counting([], {}))
        auth._finish_consent({"access_token": "a", "refresh_token": "r", "scope": scope})
        said = capsys.readouterr().out
        assert ("google-health -e GOOGLE_HEALTH_MCP_WRITE=1 -- " in said) is can_write
