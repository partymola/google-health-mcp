"""Where the next sync starts, after every way the cache can have been filled.

Google here holds a night for every date, so any date a sync should have
fetched and did not is a gap. The clock is fixed and moved by the test.
"""

import sys
import time
from datetime import date, datetime, timedelta

import pytest

from google_health_mcp import api, db
from google_health_mcp.tools import google_sync, sync_tools

_NOW = date(2026, 3, 31)


def ago(days):
    return _NOW - timedelta(days=days)


class _Cache:
    """One cache file, the clock, and every way of filling it."""

    def __init__(self, monkeypatch):
        self.now = _NOW
        self.instant = None
        self.windows = []
        self.failure = None
        cache = self

        class Clock(date):
            @classmethod
            def today(cls):
                return cache.now

        class LogClock(datetime):
            @classmethod
            def now(cls, tz=None):
                noon = datetime(cache.now.year, cache.now.month, cache.now.day, 12)
                return (cache.instant or noon).astimezone(tz)

        monkeypatch.setattr(sync_tools, "date", Clock)
        monkeypatch.setattr(db, "datetime", LogClock)
        monkeypatch.setitem(sync_tools.GOOGLE_SYNC_HANDLERS, "sleep", self._fetch)

    def _fetch(self, conn, start, end):
        if self.failure is not None:
            raise self.failure
        self.windows.append((start, end))
        nights = [start + timedelta(days=n) for n in range((end - start).days + 1)]
        for night in nights:
            db.save_sleep(conn, _night(night, google_sync.PROVIDER))
        conn.commit()
        return len(nights)

    def sync(self, **kwargs):
        return sync_tools.run_sync(["sleep"], **kwargs)["sleep"]["status"]

    def window(self, start, end):
        return self.sync(since=start.isoformat(), until=end.isoformat())

    def live(self, start, end):
        sync_tools.refresh_before_query("sleep", start, end, live=True)

    def query(self):
        sync_tools.refresh_before_query("sleep", self.now, self.now, live=False)

    def at(self, utc):
        """Set the clock to an instant, its date being the one in the local zone."""
        self.instant = datetime.fromisoformat(utc)
        self.now = self.instant.astimezone().date()

    def import_nights(self, first, last):
        conn = db.get_db()
        for n in range((last - first).days + 1):
            db.save_sleep(conn, _night(first + timedelta(days=n), None))
        conn.commit()
        db.log_sync(conn, "sleep", "import", 1)
        conn.close()

    def log(self, status="ok", reached=None):
        conn = db.get_db()
        db.log_sync(conn, "sleep", status, last_date_attempted=reached and reached.isoformat())
        conn.close()

    def cursor(self):
        conn = db.get_db()
        try:
            return db.get_last_attempted_date(conn, "sleep")
        finally:
            conn.close()

    def missing(self, first, last):
        conn = db.get_db()
        try:
            held = {
                row["date"] for row in db.query_sleep(conn, first.isoformat(), last.isoformat())
            }
        finally:
            conn.close()
        wanted = {(first + timedelta(days=n)).isoformat() for n in range((last - first).days + 1)}
        return sorted(wanted - held)


def _night(day, provider):
    row = {"date": day.isoformat(), "total_minutes": 1}
    return row if provider is None else {**row, "provider": provider}


@pytest.fixture
def cache(monkeypatch):
    return _Cache(monkeypatch)


class TestAnExplicitWindowLeavesNoGap:
    def _after_a_break(self, cache):
        cache.now = ago(40)
        cache.sync()
        cache.now = _NOW

    def test_a_live_query_after_a_break(self, cache):
        self._after_a_break(cache)
        cache.live(ago(2), _NOW)
        cache.now = _NOW + timedelta(days=1)
        assert cache.sync() == "ok"
        assert cache.missing(ago(40), cache.now) == []

    def test_a_rebuild_applied_after_a_break(self, cache):
        self._after_a_break(cache)
        report = sync_tools.rebuild(["sleep"], ago(2).isoformat(), apply=True)
        assert report["types"]["sleep"]["status"] == "ok"
        cache.now = _NOW + timedelta(days=1)
        assert cache.sync() == "ok"
        assert cache.missing(ago(40), cache.now) == []

    @pytest.mark.parametrize("since,cursor", [(29, _NOW.isoformat()), (28, None)])
    def test_a_first_rebuild_is_held_to_a_first_syncs_thirty_days(self, cache, since, cursor):
        """Counting the day before `since`, which a rebuild fetches too."""
        sync_tools.rebuild(["sleep"], ago(since).isoformat(), apply=True)
        assert cache.cursor() == cursor

    @pytest.mark.parametrize("back,moves", [(3, False), (4, True)])
    def test_a_daily_window_has_to_reach_four_days_back_to_move_the_cursor(
        self, cache, back, moves
    ):
        """The last sync reached yesterday, and the next one starts three days before that."""
        cache.sync()
        cache.now += timedelta(days=1)
        cache.sync(since=(cache.now - timedelta(days=back)).isoformat())
        assert (cache.cursor() == cache.now.isoformat()) == moves
        assert cache.missing(_NOW, cache.now) == []

    def test_a_timer_passing_since_after_an_outage(self, cache):
        """Each run covers a week, so none of them reaches the outage's first days."""
        cache.now = ago(20)
        cache.sync()
        for n in range(3, -1, -1):
            cache.now = ago(n)
            cache.sync(since=ago(n + 7).isoformat())
        assert cache.cursor() == ago(20).isoformat()
        cache.sync()
        assert cache.missing(ago(20), _NOW) == []

    def test_a_window_reaching_back_to_the_resume_point_moves_the_cursor(self, cache):
        cache.log(reached=ago(10))
        cache.window(ago(13), ago(1))
        assert cache.cursor() == ago(1).isoformat()

    def test_a_window_starting_a_day_after_the_resume_point_does_not(self, cache):
        cache.log(reached=ago(10))
        cache.window(ago(12), ago(1))
        assert cache.cursor() == ago(10).isoformat()

    @pytest.mark.parametrize("end,cursor", [(30, ago(30).isoformat()), (31, None)])
    def test_a_window_has_to_reach_the_resume_point(self, cache, end, cursor):
        cache.window(ago(40), ago(end))
        assert cache.cursor() == cursor


class TestAnEmptyCache:
    def test_a_live_query_leaves_the_first_fetch_to_the_next_sync(self, cache):
        cache.live(ago(6), _NOW)
        assert cache.sync() == "ok"
        assert cache.missing(ago(30), _NOW) == []

    def test_a_live_query_leaves_a_longer_first_fetch_too(self, cache):
        cache.live(ago(6), _NOW)
        assert cache.sync(days=90) == "ok"
        assert cache.missing(ago(90), _NOW) == []


class TestAnImportedHistory:
    def test_a_live_query_leaves_the_days_since_the_import(self, cache):
        cache.import_nights(ago(180), ago(170))
        cache.live(ago(6), _NOW)
        assert cache.sync() == "ok"
        assert cache.missing(ago(180), _NOW) == []

    def test_a_failed_first_sync_leaves_the_days_since_the_import(self, cache):
        cache.import_nights(ago(180), ago(170))
        cache.failure = api.HealthAuthError("refused")
        assert cache.sync() == "auth_error"
        cache.failure = None
        assert cache.sync() == "ok"
        assert cache.missing(ago(180), _NOW) == []

    def test_a_recent_import_does_not_shorten_the_first_fetch(self, cache):
        cache.import_nights(ago(10), ago(1))
        cache.sync()
        assert cache.windows == [(ago(30), _NOW)]

    @pytest.mark.parametrize("kwargs", [{}, {"since": ago(30).isoformat()}], ids=["next", "since"])
    def test_a_newest_date_that_is_not_one_counts_as_none(self, cache, kwargs):
        conn = db.get_db()
        db.save_sleep(conn, {"date": "2026-3-1st", "total_minutes": 1})
        conn.commit()
        conn.close()
        assert cache.sync(**kwargs) == "ok"
        assert cache.windows == [(ago(30), _NOW)]

    def test_an_import_newer_than_the_cursor_does_not_move_it(self, cache):
        cache.log(reached=ago(20))
        cache.import_nights(ago(5), ago(1))
        cache.sync()
        assert cache.windows == [(ago(23), _NOW)]


class TestTheOnceADayGate:
    def test_a_live_query_over_an_old_window_does_not_count(self, cache):
        cache.log(reached=ago(1))
        cache.live(ago(50), ago(45))
        cache.query()
        assert cache.windows[1:] == [(ago(4), _NOW)]

    def test_a_live_query_on_an_empty_cache_does_not_count(self, cache):
        cache.live(ago(6), _NOW)
        cache.query()
        assert cache.missing(ago(30), _NOW) == []

    def test_a_sync_that_reached_today_does(self, cache):
        cache.sync()
        cache.query()
        assert len(cache.windows) == 1

    @pytest.mark.parametrize("skipped,days_later", [("sleep", 2), ("hrv", 0)])
    def test_an_old_skip_or_another_types_does_not_count(self, cache, skipped, days_later):
        conn = db.get_db()
        db.log_sync(conn, skipped, "skipped")
        conn.close()
        cache.now += timedelta(days=days_later)
        cache.query()
        assert len(cache.windows) == 1

    @pytest.mark.parametrize("status", ["ok", "skipped"])
    def test_a_clock_once_wrong_still_lets_each_day_sync_once(self, cache, status):
        """The row it left is stamped, and may reach, years ahead."""
        cache.now = _NOW + timedelta(days=900)
        cache.log(status, reached=cache.now if status == "ok" else None)
        for day in (_NOW, _NOW + timedelta(days=1)):
            cache.now = day
            cache.query()
            cache.query()
        assert [end for _, end in cache.windows] == [_NOW, _NOW + timedelta(days=1)]

    def test_a_row_stamped_tomorrow_is_not_todays(self, cache):
        cache.now += timedelta(days=1)
        cache.log("skipped")
        cache.now = _NOW
        cache.query()
        assert len(cache.windows) == 1

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows has no time.tzset")
    @pytest.mark.parametrize(
        "synced,queried,syncs",
        [
            # 09:00 on 1 April in Tokyo, then 11:00 on 1 April in Los Angeles.
            ("2026-04-01T00:00:00+00:00", "2026-04-01T18:00:00+00:00", 2),
            # 08:00 on 2 April in Tokyo, then 18:00 on 1 April, two hours later.
            ("2026-04-01T23:00:00+00:00", "2026-04-02T01:00:00+00:00", 1),
        ],
        ids=["a-day-later", "two-hours-later"],
    )
    def test_a_flight_west_does_not_lengthen_the_day(
        self, cache, monkeypatch, synced, queried, syncs
    ):
        """The date a sync reached can come round again after it."""
        try:
            for zone, instant in (("JST-9", synced), ("PDT7", queried)):
                monkeypatch.setenv("TZ", zone)
                time.tzset()
                cache.at(instant)
                cache.query()
            assert len(cache.windows) == syncs
        finally:
            monkeypatch.undo()
            time.tzset()

    def test_a_live_query_that_reached_today_from_the_resume_point_does(self, cache):
        cache.log(reached=ago(1))
        cache.live(ago(6), _NOW)
        cache.query()
        assert len(cache.windows) == 1


class TestRoutesCutShortByARateLimit:
    """Google lists the newest workout first, and allows four exports a run."""

    @pytest.fixture
    def sync(self, cache, monkeypatch):
        days = [ago(n) for n in range(1, 30, 2)]
        exports = []

        def listed(data_type, start, end, view="list"):
            return [_workout(day) for day in days if start <= day < end]

        def export(name):
            exports.append(name)
            if len(exports) % 5 == 0:
                raise api.HealthRateLimitError(60)
            return "<tcx/>"

        monkeypatch.setattr(google_sync.api, "list_google_data_points", listed)
        monkeypatch.setattr(google_sync.api, "export_exercise_tcx", export)

        def run():
            result = sync_tools.run_sync(["exercise_routes"])
            return result["exercise_routes"]["status"]

        run.names = {_workout(day)["name"] for day in days}
        return run

    @staticmethod
    def _held():
        conn = db.get_db()
        try:
            return db.route_ids(conn)
        finally:
            conn.close()

    def test_every_route_arrives_in_the_end(self, sync):
        assert [sync() for _ in range(4)] == ["rate_limited"] * 3 + ["ok"]
        assert self._held() == sync.names

    def test_a_cursor_from_before_the_break_loses_none_either(self, sync):
        conn = db.get_db()
        reached = ago(29).isoformat()
        db.log_sync(conn, "exercise_routes", "ok", last_date_attempted=reached)
        conn.close()
        assert [sync() for _ in range(4)] == ["rate_limited"] * 3 + ["ok"]
        assert self._held() == sync.names

    def test_the_newest_routes_alone_do_not_hide_the_older_ones(self, sync):
        """What a release that saved the newest first left behind."""
        conn = db.get_db()
        for day in (ago(1), ago(3)):
            db.save_exercise_route(
                conn, {"log_id": _workout(day)["name"], "date": day.isoformat(), "tcx": "<tcx/>"}
            )
        conn.commit()
        db.log_sync(conn, "exercise_routes", "partial", notes="rate limited")
        conn.close()
        assert [sync() for _ in range(4)] == ["rate_limited"] * 3 + ["ok"]
        assert self._held() == sync.names

    def test_a_longer_first_fetch_cut_short_carries_on_where_it_stopped(self, cache, monkeypatch):
        """The run after it may not ask for as many days."""
        days = [ago(n) for n in (10, 40, 60, 80)]
        allowed = [_workout(ago(80))["name"]]

        def export(name):
            if name not in allowed:
                raise api.HealthRateLimitError(60)
            return "<tcx/>"

        monkeypatch.setattr(
            google_sync.api,
            "list_google_data_points",
            lambda t, start, end: [_workout(day) for day in days if start <= day < end],
        )
        monkeypatch.setattr(google_sync.api, "export_exercise_tcx", export)
        sync_tools.run_sync(["exercise_routes"], days=90)
        allowed.extend(_workout(day)["name"] for day in days)
        sync_tools.run_sync(["exercise_routes"])
        assert self._held() == set(allowed)


def _workout(day):
    # Numbered so that the oldest sorts last by name.
    number = (date.max - day).days
    return {
        "name": f"users/me/dataTypes/exercise/dataPoints/{number}",
        "exercise": {
            "exerciseMetadata": {"hasGps": True},
            "interval": {"startTime": f"{day}T09:00:00Z", "startUtcOffset": "0s"},
        },
    }


def test_a_cursor_in_the_future_does_not_hide_the_real_one(cache):
    """What a sync run under a wrong clock leaves behind, and an outage after it."""
    cache.log(reached=ago(20))
    cache.log(reached=_NOW + timedelta(days=60))
    cache.sync()
    assert cache.windows == [(ago(23), _NOW)]
