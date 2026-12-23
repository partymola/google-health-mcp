"""Exercise log and route query tools."""

from datetime import date

import anyio

from .. import api, db
from ..errors import UnknownExerciseType
from ..helpers import empty_answer, format_response, parse_date, require_auth
from ..mcp_instance import mcp
from .sync_tools import refresh_before_query

#: What a workout carries that runs long: every event, split and split summary.
_DETAIL_ARRAYS = ("exercise_events", "splits", "split_summaries")


@mcp.tool(structured_output=False)
@require_auth
async def health_get_exercises(
    start_date: str | None = None,
    end_date: str | None = None,
    exercise_type: str | None = None,
    live: bool = False,
    include_detail: bool = False,
) -> str:
    """Get exercise log entries (individual tracked activities).

    Returns exercise sessions from the local cache by default. Use live=True
    to fetch from the API. Run health_sync first to populate the cache.

    Args:
        start_date: Start date as "YYYY-MM-DD", "YYYY-MM", or "30d". Default: 30
            days back from the end date or today, whichever is earlier.
        end_date: End date as "YYYY-MM-DD", "YYYY-MM" (its last day), or "Nd".
            Default: today.
        exercise_type: Filter by activity name (case-insensitive substring match),
            e.g. "cycling", "walk", "run". Default: all types. A value matching
            no workout name the cache holds is refused, naming those, rather
            than answered as a period with no workouts.
        live: If true, re-fetch this window from the API before reading the cache.
        include_detail: If true, include every exercise event (start, pause, stop),
            split and split summary. Without it each entry carries only how many
            there are (detail_counts), null where none is stored: an imported
            workout, one Google sent none for, one synced before these were
            fetched, or a stored value that cannot be read.

    Returns exercise entries with name, duration, calories, avg heart rate,
    distance, and source (for a synced workout the recording device's name, and
    data_source.recordingMethod says whether it was logged by hand; for an
    imported one whatever the import carried), and for a synced workout also
    start and end times with their UTC offsets, active_seconds, notes, Google's
    metrics_summary whole (pace, speed, elevation, heart-rate zone durations,
    mobility), exercise_metadata (hasGps, pool length) and data_source.
    entry_id is the short id health_delete_logged_entry accepts (null for an
    imported workout); log_id is the full resource name that
    health_get_exercise_route takes.
    Note: HR data from cycling may be unreliable (optical sensor vs handlebar grip).
    """
    start, end = parse_date(start_date, end_date, default_days=30)

    await anyio.to_thread.run_sync(lambda: refresh_before_query("exercises", start, end, live))

    def _query():
        conn = db.get_db()
        try:
            if exercise_type is None:
                return db.query_exercises(conn, start.isoformat(), end.isoformat())
            # Folded here rather than in SQL, whose LOWER covers ASCII alone.
            cached = db.exercise_names(conn)
            matched = [n for n in cached if exercise_type.casefold() in n.casefold()]
            if cached and not matched:
                raise UnknownExerciseType(
                    f"No workout named like '{exercise_type}' in the cache. "
                    f"Names cached: {', '.join(cached)}."
                )
            return db.query_exercises(conn, start.isoformat(), end.isoformat(), matched)
        finally:
            conn.close()

    entries = await anyio.to_thread.run_sync(_query)

    if not entries:
        return empty_answer("No exercise entries found for this period.", live)

    for entry in entries:
        entry["entry_id"] = api.entry_id_from_name(entry.get("log_id"), "exercise")
        entry["detail_counts"] = {
            key: len(entry[key]) if isinstance(entry.get(key), list) else None
            for key in _DETAIL_ARRAYS
        }
        if not include_detail:
            for key in _DETAIL_ARRAYS:
                entry.pop(key, None)

    return format_response({"exercises": entries, "count": len(entries)})


@mcp.tool(structured_output=False)
@require_auth
async def health_get_exercise_route(log_id: str, include_tcx: bool = False) -> str:
    """Get the GPS route of one exercise, as the TCX file Google exports.

    Only exercises recorded with GPS have a route, and a sync fetches routes
    for the workouts in its own window. The TCX text carries every trackpoint
    (time, position, altitude, distance, heart rate) and can run to hundreds of
    kilobytes, so it is returned only when asked for.

    Args:
        log_id: The exercise's `log_id`, as health_get_exercises returns it.
        include_tcx: If true, include the TCX text itself.

    Returns the exercise's log_id, date and provider, and the TCX text when
    asked for.
    """
    today = date.today()
    await anyio.to_thread.run_sync(
        lambda: refresh_before_query("exercise_routes", today, today, False)
    )

    def _query():
        conn = db.get_db()
        try:
            return db.query_exercise_route(conn, log_id)
        finally:
            conn.close()

    route = await anyio.to_thread.run_sync(_query)
    if route is None:
        return format_response(
            {
                "message": f"No route for exercise '{log_id}' is in the cache.",
                "hint": (
                    "Only exercises recorded with GPS have one, and none is fetched for "
                    "a day whose workouts came from an import. A sync fetches routes "
                    "from its own window, so an older one needs a sync of "
                    "exercise_routes with since set before its date, on the host "
                    "that syncs."
                ),
            }
        )
    tcx = route.pop("tcx")
    if include_tcx:
        route["tcx"] = tcx
    return format_response(route)
