"""Opt-in write tools for logging food entries and workouts to Google Health.

Tools here, food catalog search included, are registered on the MCP server
only when `GOOGLE_HEALTH_MCP_WRITE` is truthy (`config.WRITE_ENABLED`). They
write straight to the Google Health API without touching the local SQLite
cache, keeping its reconciliation rules intact; each reply names the read that
shows the change.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Literal, get_args

import anyio

from .. import api, auth, config
from ..errors import InvalidDateError, InvalidEntryError, WriteNotGranted
from ..helpers import format_response, require_auth
from ..mcp_instance import mcp

#: Valid `MealType` values for `nutrition-log` (excluding `MEAL_TYPE_UNSPECIFIED`).
MealType = Literal[
    "BEFORE_BREAKFAST",
    "BREAKFAST",
    "BEFORE_LUNCH",
    "LUNCH",
    "BEFORE_DINNER",
    "DINNER",
    "AFTER_DINNER",
    "SNACK",
    "ANYTIME",
]
_MEAL_TYPES = frozenset(get_args(MealType))

#: Data types this module can write and delete.
WritableDataType = Literal["nutrition-log", "exercise"]
_WRITABLE_DATA_TYPES = frozenset(get_args(WritableDataType))

#: Local wall-clock timestamp: "YYYY-MM-DD HH:MM" (or with "T" / ":SS").
_LOCAL_DATETIME = re.compile(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?")
#: Exercise type enum shape: uppercase ASCII identifier (open set; Google adds values).
_EXERCISE_TYPE = re.compile(r"[A-Z][A-Z0-9_]*")
#: Single data point identifier (short ID after `dataPoints/`, never a full resource name).
_ENTRY_ID = re.compile(r"[A-Za-z0-9_-]+")

#: Sanity limits. They catch typos and invented values, not physiology.
#: A timestamp may sit this far ahead of now, for a slightly fast clock.
MAX_FUTURE_SKEW = timedelta(minutes=5)
#: How far back an entry may be dated.
MAX_LOOKBACK = timedelta(days=30)
MAX_WORKOUT_MINUTES = 24 * 60
MAX_WORKOUT_KCAL = 10_000
MAX_WORKOUT_DISTANCE_KM = 500
#: Unit-blind: the amount is in whatever unit the catalog serving uses, grams
#: or servings alike, so this catches only gross slips.
MAX_FOOD_AMOUNT = 5_000
#: Longest search query accepted.
MAX_QUERY_LENGTH = 100

_CACHE_NOTE = "The local cache was not changed, and a sync fetches only the last few days."


def _read_food(day: str) -> str:
    return (
        f"call health_get_food_log with start_date and end_date {day}, "
        "include_entries=True and live=True"
    )


def _read_workout(day: str) -> str:
    # The sync adds no Google workout to a day another provider recorded.
    return (
        f"call health_get_exercises with start_date and end_date {day} and live=True "
        "(on a day that holds imported workouts it will not appear there: look in the "
        "Google Health app instead)"
    )


_DELETE_NOTE = (
    f"{_CACHE_NOTE} A live=True read over the entry's date shows it gone "
    "(health_get_food_log also needs include_entries=True)."
)


def _now_local() -> datetime:
    """Current local aware datetime (separated so tests can fix the clock)."""
    return datetime.now().astimezone()


def _parse_local_datetime(value: str, field_name: str) -> datetime:
    """Parse a local 'YYYY-MM-DD HH:MM' timestamp into an aware local datetime."""
    if not isinstance(value, str):
        raise InvalidDateError(f"Invalid {field_name}. Use 'YYYY-MM-DD HH:MM' in local time.")
    match = _LOCAL_DATETIME.fullmatch(value)
    if not match:
        raise InvalidDateError(
            f"Invalid {field_name} '{value}'. Use 'YYYY-MM-DD HH:MM' in local time."
        )
    year, month, day, hour, minute = (int(match.group(i)) for i in range(1, 6))
    second = int(match.group(6)) if match.group(6) is not None else 0
    try:
        return datetime(year, month, day, hour, minute, second).astimezone()
    except (ValueError, OverflowError, OSError) as e:
        raise InvalidDateError(
            f"Invalid {field_name} '{value}'. Use 'YYYY-MM-DD HH:MM' in local time."
        ) from e


def _utc_rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_offset_duration(dt: datetime) -> str:
    offset = dt.utcoffset()
    seconds = int(offset.total_seconds()) if offset is not None else 0
    return f"{seconds}s"


def _session_interval(start_dt: datetime, end_dt: datetime) -> dict[str, str]:
    """Build a Google Health `SessionTimeInterval` with UTC timestamps and local offsets."""
    return {
        "startTime": _utc_rfc3339(start_dt),
        "startUtcOffset": _utc_offset_duration(start_dt),
        "endTime": _utc_rfc3339(end_dt),
        "endUtcOffset": _utc_offset_duration(end_dt),
    }


def _check_non_negative(value: float, field_name: str, maximum: float) -> None:
    if not config.is_number(value) or value < 0:
        raise InvalidEntryError(f"{field_name} must be a non-negative number.")
    if value > maximum:
        raise InvalidEntryError(f"{field_name} must be at most {maximum:,}.")


def _check_interval(start_dt: datetime, end_dt: datetime, now: datetime) -> None:
    """Refuse an entry dated in the future or more than `MAX_LOOKBACK` ago.

    Compares aware instants, so a local timestamp and a UTC one cannot be
    confused. The end is checked too: a logged workout must have finished.
    """
    latest = now + MAX_FUTURE_SKEW
    if start_dt > latest or end_dt > latest:
        raise InvalidEntryError("The entry cannot be in the future; it must have ended by now.")
    if start_dt < now - MAX_LOOKBACK:
        raise InvalidEntryError(
            f"The entry cannot be dated more than {MAX_LOOKBACK.days} days ago."
        )


def _require_write_permission(data_type: str) -> None:
    """Ensure writing is enabled, not offline, and not known to lack the write scope."""
    if config.OFFLINE_MODE:
        raise api.HealthOfflineError(
            "Offline mode is on (GOOGLE_HEALTH_MCP_OFFLINE); live API calls are disabled. "
            "Unset GOOGLE_HEALTH_MCP_OFFLINE to write entries."
        )
    if not config.WRITE_ENABLED:
        raise WriteNotGranted(
            "Write tools are disabled. Set GOOGLE_HEALTH_MCP_WRITE=1 to enable them."
        )
    missing = config.missing_write_scopes(auth.granted_scopes())
    scope_name = config.write_scope_for(data_type)
    if missing is not None and scope_name in missing:
        raise WriteNotGranted(
            f"The Google authorisation lacks {scope_name}.writeonly, so {data_type} entries "
            "cannot be written or deleted. Run: GOOGLE_HEALTH_MCP_WRITE=1 google-health-mcp auth"
        )


@require_auth
async def health_search_foods(query: str) -> str:
    """Search Google Health's food catalog by name.

    Queries the live Google Health `food` data type (under `nutrition.readonly`)
    and returns matching public catalog entries and private custom foods with
    their `food_id`, nutritional values for the default serving, and valid
    serving units (`unit_id`, unit label, and multiplier relative to the
    default serving). Pass a returned `food_id` and `unit_id` with the consumed
    `amount` to `health_log_food`. Registered only with
    `GOOGLE_HEALTH_MCP_WRITE=1`, since its only use is to feed that tool.

    This is always a live API call (the food catalog is not cached locally).
    Google matches words case-insensitively and partially ("oat" finds
    "oats"), and returns up to 10 foods across locales; use specific product
    or brand terms if results are broad. A query that matches nothing can
    still return unrelated foods, so check each name before logging one.

    Args:
        query: Food name or brand to search for (e.g. "chicken breast",
            "Isey Skyr", "oats"), at most 100 characters.

    Returns query, foods (list of matching catalog items with food_id, name,
    optional brand/language, default_serving, energy_kcal, macros, and
    servings), and count.
    """
    if not isinstance(query, str):
        raise InvalidEntryError("query must be a non-empty string.")
    cleaned = query.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise InvalidEntryError("query must be a non-empty single-line string.")
    if len(cleaned) > MAX_QUERY_LENGTH:
        raise InvalidEntryError(f"query must be at most {MAX_QUERY_LENGTH} characters.")

    foods = await anyio.to_thread.run_sync(lambda: api.search_google_foods(cleaned))
    if not foods:
        return format_response(
            {
                "query": cleaned,
                "foods": [],
                "count": 0,
                "message": (
                    "No catalog foods matched this query. Try a shorter word, the singular, "
                    "or a brand name."
                ),
            }
        )
    return format_response({"query": cleaned, "foods": foods, "count": len(foods)})


@require_auth
async def health_log_food(
    food_id: str,
    amount: float,
    unit_id: str,
    meal_type: MealType | None = None,
    time: str | None = None,
) -> str:
    """Log a catalog food entry to Google Health.

    Creates an identified `nutrition-log` data point referencing an existing
    Google Health food catalog item and serving unit. Google computes calories,
    macros, and micronutrients automatically from the catalog item and the
    consumed amount. Always call `health_search_foods` first to find a valid
    `food_id` and `unit_id` (e.g. grams). Anonymous/guessed food entries are
    not accepted. Requires `GOOGLE_HEALTH_MCP_WRITE=1` and the
    `nutrition.writeonly` OAuth scope (plus `nutrition.readonly` to verify the
    catalog item).

    Args:
        food_id: Short food catalog ID returned by `health_search_foods`
            (not a full `users/...` resource name).
        amount: Quantity consumed in the chosen serving unit (must be > 0
            and at most 5,000, e.g. 200 for 200 grams or 1.5 for 1.5 servings).
        unit_id: Short serving measurement unit ID from the catalog item's
            `servings` or `default_serving` (e.g. "147" for grams).
        meal_type: Optional meal category. Options: BEFORE_BREAKFAST,
            BREAKFAST, BEFORE_LUNCH, LUNCH, BEFORE_DINNER, DINNER,
            AFTER_DINNER, SNACK, ANYTIME.
        time: Optional local timestamp as "YYYY-MM-DD HH:MM" (defaults to now;
            UTC offset comes from this machine's local time zone). Must not
            be in the future or more than 30 days ago.

    Returns data_type, entry_id (short ID, suitable for
    `health_delete_logged_entry`), date, food_id, food_name, serving, the
    computed nutrition values Google returned, and a note naming the exact
    read that shows the entry.
    """
    if not isinstance(food_id, str) or not _ENTRY_ID.fullmatch(food_id):
        raise InvalidEntryError(
            "food_id must be a short catalog identifier from health_search_foods, "
            "not a full resource path."
        )
    if not config.is_number(amount) or amount <= 0:
        raise InvalidEntryError("amount must be a positive number.")
    if amount > MAX_FOOD_AMOUNT:
        raise InvalidEntryError(f"amount must be at most {MAX_FOOD_AMOUNT:,}.")
    if not isinstance(unit_id, str) or not _ENTRY_ID.fullmatch(unit_id):
        raise InvalidEntryError(
            "unit_id must be a short measurement unit identifier from health_search_foods, "
            "not a full resource path."
        )
    if meal_type is not None and meal_type not in _MEAL_TYPES:
        raise InvalidEntryError(f"Invalid meal_type. Use one of: {', '.join(sorted(_MEAL_TYPES))}.")

    start_dt = _parse_local_datetime(time, "time") if time is not None else _now_local()
    end_dt = (start_dt.astimezone(timezone.utc) + timedelta(seconds=1)).astimezone()
    _check_interval(start_dt, end_dt, _now_local())

    _require_write_permission("nutrition-log")

    catalog_food = await anyio.to_thread.run_sync(lambda: api.get_google_food(food_id))
    if catalog_food is None:
        raise InvalidEntryError(
            "Food item not found in the Google Health catalog. "
            "Call health_search_foods first and use a returned food_id."
        )
    servings = catalog_food.get("servings") or []
    serving_by_id = {s["unit_id"]: s for s in servings if isinstance(s, dict) and "unit_id" in s}
    if not serving_by_id:
        raise InvalidEntryError(
            "This catalog food lists no serving units, so no unit_id can be checked "
            "and it cannot be logged. Choose another food from health_search_foods."
        )
    if unit_id not in serving_by_id:
        valid_desc = ", ".join(
            f"{uid} ({s['unit']})" if s.get("unit") else uid for uid, s in serving_by_id.items()
        )
        raise InvalidEntryError(
            "unit_id is not supported for this catalog food. "
            f"Valid unit_ids from health_search_foods: {valid_desc}."
        )

    nutrition_log: dict = {
        "interval": _session_interval(start_dt, end_dt),
        "food": f"users/me/dataTypes/food/dataPoints/{food_id}",
        "serving": {
            "amount": amount,
            "foodMeasurementUnit": (
                f"users/me/dataTypes/food-measurement-unit/dataPoints/{unit_id}"
            ),
        },
    }
    if meal_type is not None:
        nutrition_log["mealType"] = meal_type

    payload = {
        "dataSource": {"recordingMethod": "MANUAL"},
        "nutritionLog": nutrition_log,
    }
    day = start_dt.date().isoformat()
    entry_id, response = await anyio.to_thread.run_sync(
        lambda: api.create_google_data_point_response("nutrition-log", payload, _read_food(day))
    )
    logged = response.get("nutritionLog")
    logged_nl = logged if isinstance(logged, dict) else {}
    logged_serving = logged_nl.get("serving") if isinstance(logged_nl.get("serving"), dict) else {}
    unit_label = logged_serving.get("foodMeasurementUnitDisplayName") or (
        serving_by_id.get(unit_id, {}).get("unit")
    )

    result: dict = {
        "data_type": "nutrition-log",
        "entry_id": entry_id,
        "date": day,
        "food_id": food_id,
        "food_name": logged_nl.get("foodDisplayName") or catalog_food.get("name"),
        "serving": {
            "amount": amount,
            "unit_id": unit_id,
            **({"unit": unit_label} if isinstance(unit_label, str) and unit_label.strip() else {}),
        },
    }
    energy = logged_nl.get("energy")
    if isinstance(energy, dict):
        kcal = api._clean_number(energy.get("kcal"))
        if kcal is not None:
            result["energy_kcal"] = kcal
    protein = api._extract_nutrient_grams(logged_nl.get("nutrients"), "PROTEIN")
    if protein is not None:
        result["protein_g"] = protein
    carbs = logged_nl.get("totalCarbohydrate")
    if isinstance(carbs, dict):
        carbs_g = api._clean_number(carbs.get("grams"))
        if carbs_g is not None:
            result["carbs_g"] = carbs_g
    fat = logged_nl.get("totalFat")
    if isinstance(fat, dict):
        fat_g = api._clean_number(fat.get("grams"))
        if fat_g is not None:
            result["fat_g"] = fat_g
    result["note"] = f"{_CACHE_NOTE} To see this entry, {_read_food(day)}."
    return format_response(result)


@require_auth
async def health_log_workout(
    exercise_type: str,
    start: str,
    duration_minutes: float,
    kcal: float | None = None,
    distance_km: float | None = None,
    notes: str | None = None,
) -> str:
    """Log a workout session to Google Health.

    Creates an `exercise` data point directly in Google Health. Requires
    `GOOGLE_HEALTH_MCP_WRITE=1` and the `activity_and_fitness.writeonly` OAuth
    scope.

    Args:
        exercise_type: Google Health ExerciseType enum value (case-insensitive,
            e.g. "RUNNING", "WALKING", "BIKING", "STRENGTH_TRAINING",
            "WEIGHTLIFTING", "SWIMMING", "HIKING", "YOGA", "HIIT", "WORKOUT",
            "OTHER"). Open set; Google rejects unknown values with 400.
        start: Local start time as "YYYY-MM-DD HH:MM" (UTC offset comes from
            this machine's local time zone). The workout must have ended by
            now and started no more than 30 days ago.
        duration_minutes: Workout duration in minutes (must be > 0 and at
            most 1,440, i.e. 24 hours).
        kcal: Optional total calories burned in kilocalories (0 to 10,000).
        distance_km: Optional total distance in kilometres (0 to 500;
            converted to millimetres for the API).
        notes: Optional free-form notes for the workout.

    Returns data_type, entry_id (short ID, suitable for
    `health_delete_logged_entry`), date, and a note naming the exact read that
    shows the workout.
    """
    if not isinstance(exercise_type, str) or not exercise_type.strip():
        raise InvalidEntryError("exercise_type must be a non-empty string.")
    normalised_type = exercise_type.strip().upper()
    if (
        not _EXERCISE_TYPE.fullmatch(normalised_type)
        or normalised_type == "EXERCISE_TYPE_UNSPECIFIED"
    ):
        raise InvalidEntryError(
            "exercise_type must be a Google Health ExerciseType identifier (e.g. 'RUNNING')."
        )
    if not config.is_number(duration_minutes) or duration_minutes <= 0:
        raise InvalidEntryError("duration_minutes must be a positive number.")
    if duration_minutes > MAX_WORKOUT_MINUTES:
        raise InvalidEntryError(
            f"duration_minutes must be at most {MAX_WORKOUT_MINUTES:,} (24 hours)."
        )
    duration_seconds = round(duration_minutes * 60)
    if duration_seconds < 1:
        raise InvalidEntryError("duration_minutes must be at least one second.")
    if kcal is not None:
        _check_non_negative(kcal, "kcal", MAX_WORKOUT_KCAL)
    if distance_km is not None:
        _check_non_negative(distance_km, "distance_km", MAX_WORKOUT_DISTANCE_KM)
    if notes is not None and not isinstance(notes, str):
        raise InvalidEntryError("notes must be a string.")

    start_dt = _parse_local_datetime(start, "start")
    end_dt = (start_dt.astimezone(timezone.utc) + timedelta(seconds=duration_seconds)).astimezone()
    _check_interval(start_dt, end_dt, _now_local())

    _require_write_permission("exercise")

    metrics_summary: dict = {}
    if kcal is not None:
        metrics_summary["caloriesKcal"] = kcal
    if distance_km is not None:
        metrics_summary["distanceMillimeters"] = round(distance_km * 1_000_000, 3)

    exercise: dict = {
        "interval": _session_interval(start_dt, end_dt),
        "exerciseType": normalised_type,
        "activeDuration": f"{duration_seconds}s",
        "metricsSummary": metrics_summary,
    }
    if notes is not None and notes.strip():
        exercise["notes"] = notes.strip()

    payload = {
        "dataSource": {"recordingMethod": "MANUAL"},
        "exercise": exercise,
    }
    day = start_dt.date().isoformat()
    entry_id = await anyio.to_thread.run_sync(
        lambda: api.create_google_data_point("exercise", payload, _read_workout(day))
    )
    return format_response(
        {
            "data_type": "exercise",
            "entry_id": entry_id,
            "date": day,
            "note": f"{_CACHE_NOTE} To see this workout, {_read_workout(day)}.",
        }
    )


@require_auth
async def health_delete_logged_entry(
    data_type: WritableDataType,
    entry_id: str,
) -> str:
    """Delete a food entry or workout that this app created in Google Health.

    Google's `.writeonly` scopes only permit deleting entries created by this
    OAuth client, not entries recorded in the Fitbit app or by another app.
    Requires `GOOGLE_HEALTH_MCP_WRITE=1` and the matching `.writeonly` scope.

    Args:
        data_type: Data type of the entry. Options: nutrition-log, exercise.
        entry_id: Short entry identifier: the `entry_id` returned by
            `health_log_food` or `health_log_workout`, or the `entry_id` field
            of an entry from `health_get_food_log` (with include_entries) or
            `health_get_exercises` (not their `log_id`, which is a full
            resource name).

    Returns data_type, entry_id, deleted=True and a note, only when Google's
    answer lists the entry as deleted. A reply that deletes nothing, as Google
    gives for an entry already deleted, is refused as not found; any other
    answer is reported as an unknown result.
    """
    if data_type not in _WRITABLE_DATA_TYPES:
        raise InvalidEntryError(
            f"Invalid data_type. Use one of: {', '.join(sorted(_WRITABLE_DATA_TYPES))}."
        )
    if not isinstance(entry_id, str) or not _ENTRY_ID.fullmatch(entry_id):
        raise InvalidEntryError(
            "entry_id must be a short entry identifier (letters, digits, '-' or '_'). "
            "Pass the entry_id field from health_get_exercises or health_get_food_log, "
            "not log_id or a full resource path."
        )

    _require_write_permission(data_type)

    await anyio.to_thread.run_sync(lambda: api.delete_google_data_point(data_type, entry_id))
    return format_response(
        {
            "data_type": data_type,
            "entry_id": entry_id,
            "deleted": True,
            "note": _DELETE_NOTE,
        }
    )


_WRITE_TOOLS = (
    health_search_foods,
    health_log_food,
    health_log_workout,
    health_delete_logged_entry,
)


def register_write_tools() -> None:
    """Register the opt-in write tools on the shared MCP server."""
    for tool in _WRITE_TOOLS:
        mcp.tool(structured_output=False)(tool)


if config.WRITE_ENABLED:
    register_write_tools()
