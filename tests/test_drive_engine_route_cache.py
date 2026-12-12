"""Cross-sweep route reuse and live departure-window refreshes (#437)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "skills" / "travel-core"))
sys.path.insert(0, str(REPO_ROOT / "skills" / "flight-assist"))
sys.path.insert(0, str(REPO_ROOT / "skills" / "drive-engine"))

import pytest  # noqa: E402
import route_cache  # noqa: E402
from maps_client import MapsClient, MapsError, TravelTime  # noqa: E402
from reconcile_sweep import _SweepMaps, make_route  # noqa: E402
from route_cache import load_routes, route_when  # noqa: E402

pytestmark = pytest.mark.route_cache

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
PAIR = ("12 Example St", "BNA")


class Maps(MapsClient):
    def __init__(self, seconds: int = 1800, fail: bool = False):
        super().__init__("offline")
        self.calls: list[tuple[str, str]] = []
        self.seconds = seconds
        self.fail = fail

    def travel_time(self, origin, destination, **_):
        self.calls.append((origin, destination))
        if self.fail:
            raise MapsError("OVER_QUERY_LIMIT", "quota")
        return TravelTime(self.seconds, None, 1, 25000, origin, destination, "google")


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("DRIVE_PLANNER_STATE_DIR", str(tmp_path))
    return tmp_path


def sweep(maps: Maps, now: datetime, distances: dict | None = None):
    return make_route(_SweepMaps(maps), persisted=load_routes(), now=now, distances=distances)


def test_distant_drive_is_reused_by_later_sweeps_within_the_ttl():
    first = Maps()
    arrives = NOW + timedelta(days=10)
    assert route_when(sweep(first, NOW), *PAIR, arrives=arrives) == timedelta(minutes=30)
    later = Maps(seconds=5400)
    distances: dict = {}
    route = sweep(later, NOW + timedelta(hours=23), distances)
    assert route_when(route, *PAIR, arrives=arrives) == timedelta(minutes=30)
    assert later.calls == []
    assert distances == {PAIR: 25.0}


def test_near_term_drive_refreshes_a_distant_estimate():
    soon = NOW + timedelta(hours=3)
    route_when(sweep(Maps(), NOW), *PAIR, arrives=soon)
    later = Maps(seconds=2700)
    route = sweep(later, NOW + timedelta(hours=1))
    assert route_when(route, *PAIR, arrives=soon) == timedelta(minutes=45)
    assert route_when(route, *PAIR, arrives=soon) == timedelta(minutes=45)
    assert later.calls == [PAIR]


def test_expired_entry_is_routed_again():
    sweep(Maps(), NOW)(*PAIR)
    later = Maps(seconds=2400)
    assert sweep(later, NOW + timedelta(hours=25))(*PAIR) == timedelta(minutes=40)
    assert later.calls == [PAIR]


def test_failure_is_not_kept_across_sweeps():
    assert sweep(Maps(fail=True), NOW)(*PAIR) is None
    later = Maps()
    assert sweep(later, NOW + timedelta(minutes=30))(*PAIR) == timedelta(minutes=30)
    assert later.calls == [PAIR]


def test_unreadable_or_unsupported_file_routes_live(state, capsys):
    path = state / "route-cache.json"
    path.write_text("{not json", encoding="utf-8")
    assert load_routes() == {}
    path.write_text(json.dumps({"schema_version": 99, "routes": []}), encoding="utf-8")
    assert load_routes() == {}
    assert "route cache" in capsys.readouterr().err


def test_store_drops_entries_past_the_ttl(state):
    sweep(Maps(), NOW)(*PAIR)
    route_cache.store_routes(load_routes(), now=NOW + timedelta(hours=25))
    assert json.loads((state / "route-cache.json").read_text())["routes"] == []


def test_entry_dated_in_the_future_is_not_fresh():
    sweep(Maps(), NOW + timedelta(hours=1))(*PAIR)
    later = Maps()
    sweep(later, NOW)(*PAIR)
    assert later.calls == [PAIR]


def test_arrival_time_is_measured_from_the_drive_start():
    arrives = NOW + timedelta(hours=5)
    route_when(sweep(Maps(seconds=7200), NOW), *PAIR, arrives=arrives)
    later = Maps(seconds=7200)
    route = sweep(later, NOW + timedelta(minutes=90))
    # A two-hour drive arriving in 3.5 h starts in 1.5 h, inside the horizon.
    route_when(route, *PAIR, arrives=arrives)
    assert later.calls == [PAIR]


def test_invalid_utf8_cache_routes_live(state):
    (state / "route-cache.json").write_bytes(b"\xff\xfe not utf-8")
    assert load_routes() == {}


def test_a_departure_time_is_not_shifted_by_the_drive_duration():
    route_when(sweep(Maps(seconds=6 * 3600), NOW), *PAIR, starts=NOW + timedelta(hours=7))
    later = Maps(seconds=6 * 3600)
    route = sweep(later, NOW + timedelta(minutes=30))
    # A six-hour drive departing in seven hours is not near-term yet.
    route_when(route, *PAIR, starts=NOW + timedelta(hours=7))
    assert later.calls == []
    route_when(route, *PAIR, starts=NOW + timedelta(hours=2))
    assert later.calls == [PAIR]


def test_a_drive_already_under_way_is_not_refreshed():
    route_when(sweep(Maps(), NOW), *PAIR, starts=NOW - timedelta(days=1))
    later = Maps()
    route = sweep(later, NOW + timedelta(minutes=30))
    assert route_when(route, *PAIR, starts=NOW - timedelta(days=1)) == timedelta(minutes=30)
    assert later.calls == []


def test_an_arrival_still_ahead_is_refreshed_even_if_the_estimated_start_passed():
    sweep(Maps(seconds=3600), NOW)(*PAIR)
    later = Maps(seconds=1800)
    route = sweep(later, NOW + timedelta(minutes=30))
    assert route_when(route, *PAIR, arrives=NOW + timedelta(hours=1)) == timedelta(minutes=30)
    assert later.calls == [PAIR]


def test_a_failed_near_term_refresh_is_retried_next_sweep():
    sweep(Maps(seconds=3600), NOW)(*PAIR)
    arrive = NOW + timedelta(hours=2)
    assert (
        route_when(sweep(Maps(fail=True), NOW + timedelta(minutes=30)), *PAIR, arrives=arrive)
        is None
    )
    retry = Maps()
    route_when(sweep(retry, NOW + timedelta(hours=1)), *PAIR, arrives=arrive)
    assert retry.calls == [PAIR]


def test_a_past_arrival_is_not_refreshed():
    route_when(sweep(Maps(), NOW), *PAIR, arrives=NOW)
    later = Maps()
    route_when(sweep(later, NOW + timedelta(hours=1)), *PAIR, arrives=NOW)
    assert later.calls == []


def test_a_failed_live_refresh_does_not_poison_cached_callers():
    initial = sweep(Maps(), NOW)
    initial(*PAIR)
    route_when(initial, *PAIR, starts=NOW + timedelta(days=5))
    route = sweep(Maps(fail=True), NOW + timedelta(minutes=30))
    assert route_when(route, *PAIR, starts=NOW + timedelta(hours=1)) is None
    assert route_when(route, *PAIR, starts=NOW + timedelta(hours=1)) is None
    assert route(*PAIR) == timedelta(minutes=30)
    assert route_when(route, *PAIR, starts=NOW + timedelta(days=5)) == timedelta(minutes=30)


def test_unchanged_live_departure_windows_reuse_the_cache_across_sweeps():
    first = Maps()
    starts = NOW + timedelta(minutes=90)
    arrives = NOW + timedelta(minutes=105)
    route = sweep(first, NOW)
    route_when(route, *PAIR, starts=starts)
    route_when(route, *PAIR, arrives=arrives)
    assert first.calls == [PAIR, PAIR]

    later = Maps(seconds=2700)
    route = sweep(later, NOW + timedelta(minutes=30))
    assert route_when(route, *PAIR, starts=starts) == timedelta(minutes=30)
    assert route_when(route, *PAIR, arrives=arrives) == timedelta(minutes=30)
    assert later.calls == []
    assert route_when(route, *PAIR, starts=starts + timedelta(minutes=15)) == timedelta(minutes=45)
    assert later.calls == [PAIR]
    assert route_when(route, PAIR[0], "New destination", starts=starts) == timedelta(minutes=45)
    assert route_when(route, "New origin", PAIR[1], starts=starts) == timedelta(minutes=45)
    assert later.calls == [PAIR, (PAIR[0], "New destination"), ("New origin", PAIR[1])]


@pytest.mark.parametrize("anchor", ["starts", "arrives"])
def test_rescheduling_back_reuses_its_own_distant_estimate(anchor):
    original = NOW + timedelta(days=1)
    changed = original + timedelta(hours=5)
    first = Maps()
    assert route_when(sweep(first, NOW), *PAIR, **{anchor: original}) == timedelta(minutes=30)
    assert first.calls == [PAIR]

    later = Maps(seconds=2700)
    route = sweep(later, NOW + timedelta(minutes=30))
    assert route_when(route, *PAIR, **{anchor: changed}) == timedelta(minutes=45)
    assert later.calls == [PAIR]

    last = Maps(seconds=3600)
    route = sweep(last, NOW + timedelta(hours=1))
    assert route_when(route, *PAIR, **{anchor: original}) == timedelta(minutes=30)
    assert route_when(route, *PAIR, **{anchor: changed}) == timedelta(minutes=45)
    assert last.calls == []
