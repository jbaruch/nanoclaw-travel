"""Tests for skills/flight-assist/precheck.py.

End-to-end orchestration tests with mocked ByAirClient + MapsClient
+ tmp state dir, exercising the precheck contract documented in
SKILL.md (forthcoming PR). The tests run the same `_run_cycle()`
entry-point the script invokes but bypass the outer-boundary catch
so a programming bug in the modules under test surfaces directly.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from helpers import must

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "skills" / "flight-assist"))
sys.path.insert(0, str(REPO_ROOT / "skills" / "travel-core"))

import precheck  # noqa: E402

# Insert the shipped bundle path before importing its delivery module.
from maps_client import MapsClient, TomTomClient, TravelTime  # noqa: E402
from maps_daily import MapsDaily  # noqa: E402
from notification_delivery import DeliveryBusy, notification_store  # noqa: E402
from operator_tz import OperatorTz  # noqa: E402
from state import (  # noqa: E402
    CURRENT_LOCATION_FILE,
    CURRENT_LOCATION_SCHEMA_VERSION,
    StateError,
    read_flight_state,
    write_active_flights,
    write_config,
    write_flight_state,
)


@pytest.fixture
def state_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "state" / "flight-assist"
    monkeypatch.setenv("FLIGHT_ASSIST_STATE_DIR", str(root))
    monkeypatch.setenv("BYAIR_MCP_URL", "https://api.byairapp.example/mcp?api_key=test")
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    return root


def _byair_flight(
    *,
    flight_id: int = 12345,
    computed_status: str = "scheduled",
    dep_gate: str | None = None,
    dep_terminal: str | None = None,
    dep_time: str | None = "2026-05-18T17:00:00+00:00",
    baggage: str | None = None,
    inbound: dict | None = None,
) -> dict:
    """Build the raw shape get_flight() would return."""
    return {
        "id": flight_id,
        "code": "XX123",
        "computed_status": computed_status,
        "computed_status_detail": "...",
        "computed_phase_progress": None,
        "computed_phase_risk": None,
        "computed_phase_overdue": None,
        "depGate": dep_gate,
        "arrGate": None,
        "depTerminal": dep_terminal,
        "arrTerminal": None,
        "depTime": dep_time,
        "arrTime": None,
        "scheduledDepTime": "2026-05-18T17:00:00+00:00",
        "scheduledArrTime": "2026-05-18T20:00:00+00:00",
        "baggage": baggage,
        "inbound": inbound or {},
        "position": {"currentPosition": {}},
        "depAirport": {"id": 20, "name": "San Francisco International Airport"},
        "arrAirport": {"id": 28, "name": "Phoenix"},
        "trip_id": 678,
    }


def _scheduled_snapshot(*, code: str = "XX123") -> dict:
    """Minimal scheduled-status snapshot for tests asserting cadence-gate behavior."""
    return {
        "code": code,
        "computed_status": "scheduled",
        "computed_status_detail": "...",
        "computed_phase_progress": None,
        "computed_phase_risk": None,
        "computed_phase_overdue": None,
        "dep_gate": None,
        "arr_gate": None,
        "dep_terminal": None,
        "arr_terminal": None,
        "dep_time": "2026-05-18T17:00:00+00:00",
        "arr_time": None,
        "baggage": None,
        "inbound": {
            "aircraft_model": None,
            "registration": None,
            "flew": None,
            "predicted_delay_minutes": None,
        },
        "position_lat": None,
        "position_lon": None,
    }


def _write_open_travel_db(tmp_path: Path) -> str:
    """Write a travel-db that is in-window deterministically via the fail-open
    path (a missing `trips` key → the #147 gate fails open), so a subprocess run
    on the real clock reaches the poll path without a rot-prone date fixture.
    Returns the path as a string for the child env."""
    p = tmp_path / "travel-db.json"
    p.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    return str(p)


def test_trim_to_snapshot_captures_resolved_airports():
    """#159 Bug 2: the snapshot persists the resolved dep/arr airport code+name
    off the byAir payload, so the day-before compose renders the airport instead
    of free-typing a name from the numeric id."""
    raw = _byair_flight()
    raw["depAirport"] = {"id": 12, "code": "JFK", "name": "John F. Kennedy International Airport"}
    raw["arrAirport"] = {"id": 98, "code": "BNA", "name": "Nashville International Airport"}

    snapshot = precheck._trim_to_snapshot(raw)

    assert snapshot["dep_airport_code"] == "JFK"
    assert snapshot["dep_airport_name"] == "John F. Kennedy International Airport"
    assert snapshot["arr_airport_code"] == "BNA"
    assert snapshot["arr_airport_name"] == "Nashville International Airport"


def test_trim_to_snapshot_airports_absent_tolerant():
    """A payload missing the airport dicts (or their code/name) yields None for
    the resolved fields rather than raising — the compose degrades, the poll
    survives."""
    raw = _byair_flight()
    raw.pop("depAirport", None)
    raw["arrAirport"] = {"id": 98}  # id only, no code/name

    snapshot = precheck._trim_to_snapshot(raw)

    assert snapshot["dep_airport_code"] is None
    assert snapshot["dep_airport_name"] is None
    assert snapshot["arr_airport_code"] is None
    assert snapshot["arr_airport_name"] is None


def _phase_markers() -> dict:
    return {
        "day_before_fired": False,
        "time_to_leave_fired": False,
        "boarding_fired": False,
        "arrival_logistics_fired": False,
        "landed_acknowledged": False,
        "connection_at_risk_fired": False,
        "gate_assignment_fired": False,
    }


def test_build_flight_state_preserves_marketing_code_over_operating_designator():
    """#159 Bug 1: sync_tripit seeds the marketing designator (DL4908) from
    byAir list_trips; the poll's get_flight returns the operating designator
    (9E4908) for a codeshare. The poll must preserve the seeded marketing code —
    on both the top-level record and the persisted snapshot — never overwrite it
    with the operating code."""
    prior = _make_state(flight_id=7175544, code="DL4908")
    raw_flight = _byair_flight(flight_id=7175544)
    raw_flight["code"] = "9E4908"  # get_flight's operating designator
    new_snapshot = precheck._trim_to_snapshot(raw_flight)
    assert new_snapshot["code"] == "9E4908"  # the raw slice mirrors get_flight...

    state = precheck._build_flight_state(
        flight_id=7175544,
        prior_state=prior,
        raw_flight=raw_flight,
        new_snapshot=new_snapshot,
        phase_markers=_phase_markers(),
        now_utc=datetime(2026, 7, 12, 12, 0, 0, tzinfo=UTC),
    )

    assert state["code"] == "DL4908"  # ...but the record keeps the marketing code
    assert state["last_snapshot"]["code"] == "DL4908"  # and the snapshot is realigned


def test_build_flight_state_seeds_code_from_poll_when_no_prior():
    """With no prior seed (flight first seen via the poll), the poll's code is
    the best available — used for both the record and the snapshot."""
    raw_flight = _byair_flight(flight_id=7175544)
    raw_flight["code"] = "9E4908"
    new_snapshot = precheck._trim_to_snapshot(raw_flight)

    state = precheck._build_flight_state(
        flight_id=7175544,
        prior_state=None,
        raw_flight=raw_flight,
        new_snapshot=new_snapshot,
        phase_markers=_phase_markers(),
        now_utc=datetime(2026, 7, 12, 12, 0, 0, tzinfo=UTC),
    )

    assert state["code"] == "9E4908"
    assert state["last_snapshot"]["code"] == "9E4908"


def _make_state(flight_id: int = 12345, **overrides) -> dict:
    base = {
        "flight_id": flight_id,
        "code": "XX123",
        "ownership": "mine",
        "trip_id": 678,
        "scheduled_dep_time": "2026-05-18T17:00:00+00:00",
        "scheduled_arr_time": "2026-05-18T20:00:00+00:00",
        "dep_airport_id": 20,
        "arr_airport_id": 28,
        "last_polled_at": "2026-05-18T16:00:00Z",
        "last_snapshot": None,
        "phase_markers": {
            "day_before_fired": False,
            "time_to_leave_fired": False,
            "boarding_fired": False,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": False,
        },
        "last_wake_at": None,
        "last_wake_reason": None,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Origin-resolution ladder (issue #18)
# ---------------------------------------------------------------------------


def _write_current_location(
    state_root: Path,
    *,
    latitude: float = 59.6519,
    longitude: float = 17.9186,
    captured_at: str,
) -> None:
    """Write a valid host-owned location snapshot to the per-test
    state dir. Stamps the canonical `schema_version` so the non-owner
    reader gate in `state.read_current_location` accepts the payload —
    host-side writes carry this field per state-schema.md. Filename is
    sourced from the production constant so a plugin-side rename can't
    leave these fixtures pointing at the old path."""
    state_root.mkdir(parents=True, exist_ok=True)
    (state_root / CURRENT_LOCATION_FILE).write_text(
        json.dumps(
            {
                "schema_version": CURRENT_LOCATION_SCHEMA_VERSION,
                "latitude": latitude,
                "longitude": longitude,
                "captured_at": captured_at,
            }
        )
    )


def test_origin_ladder_prefers_fresh_current_location(state_root: Path):
    """Fresh `current-location.json` (≤ 30 min old) wins over
    `home_address` — the time-to-leave query uses the live coordinates
    formatted as `"lat,lng"` (the Distance Matrix API accepts the
    numeric pair natively)."""
    now = datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC)
    _write_current_location(state_root, captured_at="2026-05-20T11:40:00Z")
    origin = precheck._resolve_time_to_leave_origin(
        home_address="1 Infinite Loop, Cupertino, CA", now_utc=now
    )
    assert origin == "59.6519,17.9186"


def test_origin_ladder_falls_back_to_home_when_location_stale(state_root: Path):
    """A stale snapshot (older than `_MAX_CURRENT_LOCATION_AGE_MINUTES`)
    is ignored; the precheck falls back to `home_address`."""
    now = datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC)
    _write_current_location(state_root, captured_at="2026-05-20T11:00:00Z")  # 60 min old
    origin = precheck._resolve_time_to_leave_origin(
        home_address="1 Infinite Loop, Cupertino, CA", now_utc=now
    )
    assert origin == "1 Infinite Loop, Cupertino, CA"


def test_origin_ladder_ignores_future_captured_at(state_root: Path):
    """A `captured_at` later than `now_utc` is rejected as untrusted
    (clock skew / corruption) — fall back to `home_address` rather
    than honour a snapshot from the future."""
    now = datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC)
    _write_current_location(state_root, captured_at="2026-05-20T13:00:00Z")
    origin = precheck._resolve_time_to_leave_origin(
        home_address="1 Infinite Loop, Cupertino, CA", now_utc=now
    )
    assert origin == "1 Infinite Loop, Cupertino, CA"


def test_origin_ladder_falls_back_to_home_when_location_missing(state_root: Path):
    """No `current-location.json` on disk → `home_address` is the
    origin (today's behaviour, preserved)."""
    now = datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC)
    origin = precheck._resolve_time_to_leave_origin(
        home_address="1 Infinite Loop, Cupertino, CA", now_utc=now
    )
    assert origin == "1 Infinite Loop, Cupertino, CA"


def test_origin_ladder_returns_none_when_no_origin(state_root: Path):
    """No location AND no home_address → None; the caller skips the
    maps query entirely. Today's silent-failure mode for a user who
    completed neither `/setup` nor live-location sharing."""
    now = datetime(2026, 5, 20, 12, 0, 0, tzinfo=UTC)
    origin = precheck._resolve_time_to_leave_origin(home_address=None, now_utc=now)
    assert origin is None


# ---------------------------------------------------------------------------
# Cycle-level tests
# ---------------------------------------------------------------------------


def test_no_active_flights_yields_no_events(state_root: Path):
    """Empty active-flights index returns []."""
    write_active_flights([])
    with patch("precheck.ByAirClient.from_env"):
        events = precheck._run_cycle(now_utc=datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC))
    assert events == []


def test_optional_invalid_ev_preferences_do_not_stop_flight_alert_polling(state_root: Path):
    write_active_flights([12345])
    write_config({"home_address": "Home"})
    path = state_root / "config.json"
    payload = json.loads(path.read_text())
    payload["ev_planning"] = {"schema_version": 99}
    path.write_text(json.dumps(payload))
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight(flight_id=12345)
        events = precheck._run_cycle(
            now_utc=datetime(2026, 5, 18, 16, tzinfo=UTC), operator_tz_reader=lambda: None
        )
    assert client.return_value.get_flight.call_count == 1
    assert "day_before" in [event["event"]["reason"] for event in events]


def test_run_cycle_passes_bounded_per_call_timeout_to_byair_client(state_root: Path):
    """`_run_cycle` must instantiate ByAirClient with the bounded per-call timeout.

    The 8s cap is the load-bearing fix for #28 — without it the outer 30s
    execFile budget races the client's default 30s and the whole cycle dies
    as execfile-error. Pin the value here so a future refactor cannot
    silently drop or rename the kwarg.
    """
    write_active_flights([])
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        precheck._run_cycle(now_utc=datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC))
    mock_byair_from_env.assert_called_once_with(timeout=precheck._BYAIR_CALL_TIMEOUT_SECONDS)
    assert precheck._BYAIR_CALL_TIMEOUT_SECONDS == 6.0


def test_run_cycle_passes_bounded_per_call_timeout_to_maps_client(state_root: Path, monkeypatch):
    """`_run_cycle` must instantiate MapsClient with the bounded per-call timeout.

    The Maps query runs inside `_process_flight` stacked on the byAir poll. The
    MapsClient default is 10s, which (added to the byAir 8s) overran the 30s
    agent-runner hard-kill and surfaced as execfile-error
    (jbaruch/nanoclaw#562). Pin the kwarg + value so a refactor can't silently
    drop it.
    """
    write_active_flights([])
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "synthetic-key")
    with patch("precheck.MapsClient.from_env") as mock_maps_from_env:
        precheck._run_cycle(now_utc=datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC))
    mock_maps_from_env.assert_called_once_with(
        timeout=precheck._MAPS_HTTP_CALL_TIMEOUT_SECONDS,
        caller="flight-assist",
        retry_street_address=False,
    )
    assert precheck._MAPS_HTTP_CALL_TIMEOUT_SECONDS == 2.0
    assert precheck._MAPS_CALL_TIMEOUT_SECONDS == 8.0


def test_poll_headroom_covers_byair_plus_maps_worst_case():
    """Regression guard for the execfile-error hard-kill (jbaruch/nanoclaw#562).

    A single `_process_flight` does one byAir poll AND one Maps query. The
    poll-loop headroom reserved before the 30s kill must cover BOTH, or a
    flight started just under the budget overruns and the whole cycle is
    killed. The earlier headroom (10s) only covered the byAir poll.
    """
    assert (
        precheck._CYCLE_POLL_HEADROOM_SECONDS
        >= precheck._BYAIR_CALL_TIMEOUT_SECONDS + precheck._MAPS_CALL_TIMEOUT_SECONDS
    )
    # The budget must still leave positive time to start at least one poll.
    assert precheck._CYCLE_WALL_CLOCK_BUDGET_SECONDS > 0


def test_first_cycle_for_new_flight_writes_state_and_fires_day_before(state_root: Path):
    """First poll past T-24h: write snapshot AND fire the day_before event."""
    write_active_flights([12345])
    fake_flight = _byair_flight(flight_id=12345)

    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)  # T-1h, well past day-before window
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    # Multiple events expected: day_before (T-1h, well past T-24h) +
    # arrival_logistics (T-arr-15min check at T-arr-4h = false; not fired)
    persisted = read_flight_state(12345)
    assert persisted is not None
    assert persisted["last_snapshot"]["computed_status"] == "scheduled"
    # day_before should fire on first cycle since we're past T-24h
    reasons = [e["event"]["reason"] for e in events]
    assert "day_before" in reasons


# --- #300: the day_before label comes from the operator's zone, read once ---


class _CountingReader:
    def __init__(self, zone: OperatorTz | None):
        self.zone = zone
        self.calls = 0

    def __call__(self) -> OperatorTz | None:
        self.calls += 1
        return self.zone


_CHICAGO = OperatorTz(
    tz="America/Chicago", local_now="2026-05-18T11:00:00-05:00", local_date="2026-05-18"
)


def _day_before_events(events: list[dict]) -> list[dict]:
    return [e["event"] for e in events if e["event"]["reason"] == "day_before"]


def test_day_before_carries_the_label_from_the_operator_zone(state_root: Path):
    """dep 17:00Z on May 18 = 12:00 CDT; now 16:00Z = 11:00 CDT the same day → today."""
    write_active_flights([12345])
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = _byair_flight(flight_id=12345)
        events = precheck._run_cycle(now_utc=fake_now, operator_tz_reader=reader)
    [event] = _day_before_events(events)
    assert event["day_label"] == "today"
    assert event["day_label_tz"] == "America/Chicago"
    assert event["hours_until_dep"] == 1
    assert reader.calls == 1


def test_day_before_without_a_zone_carries_the_explicit_date(state_root: Path):
    write_active_flights([12345])
    reader = _CountingReader(None)
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = _byair_flight(flight_id=12345)
        events = precheck._run_cycle(now_utc=fake_now, operator_tz_reader=reader)
    [event] = _day_before_events(events)
    assert event["day_label"] == "2026-05-18"
    assert event["day_label_tz"] is None
    assert reader.calls == 1


def test_operator_zone_is_read_once_per_cycle_across_flights(state_root: Path):
    """Three fresh flights all inside the window fire three day_befores off ONE
    reader spawn — the memo is per cycle, not per flight."""
    write_active_flights([111, 222, 333])
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = lambda flight_id: _byair_flight(
            flight_id=flight_id
        )
        events = precheck._run_cycle(
            now_utc=fake_now, monotonic=lambda: 0.0, operator_tz_reader=reader
        )
    assert len(_day_before_events(events)) == 3
    assert reader.calls == 1


def test_operator_zone_is_not_read_for_a_flight_more_than_a_day_out(state_root: Path):
    """Copilot on #307: a first-seen flight is polled with no horizon check, so
    the zone must wait for the day_before gate itself, not just an unfired
    marker. dep 17:00Z May 18, now 12:00Z May 16: 53h out, no label, no spawn."""
    write_active_flights([12345])
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 16, 12, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = _byair_flight(flight_id=12345)
        events = precheck._run_cycle(now_utc=fake_now, operator_tz_reader=reader)
    assert _day_before_events(events) == []
    assert reader.calls == 0


def test_operator_zone_is_not_read_when_every_day_before_already_fired(state_root: Path):
    markers = _phase_markers()
    markers["day_before_fired"] = True
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T15:00:00Z",
        last_snapshot=_scheduled_snapshot(),
        phase_markers=markers,
    )
    write_flight_state(prior)
    write_active_flights([12345])
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = _byair_flight(flight_id=12345)
        events = precheck._run_cycle(now_utc=fake_now, operator_tz_reader=reader)
    assert _day_before_events(events) == []
    assert reader.calls == 0


def test_gate_change_fires_after_readout(state_root: Path):
    """After the gate_assignment readout has fired, a later gate move surfaces
    as gate_change (#103 acceptance: gate change after the readout, in-window)."""
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T15:00:00Z",
        last_snapshot={
            "code": "XX123",
            "computed_status": "scheduled",
            "computed_status_detail": "...",
            "computed_phase_progress": None,
            "computed_phase_risk": None,
            "computed_phase_overdue": None,
            "dep_gate": "B25",
            "arr_gate": None,
            "dep_terminal": None,
            "arr_terminal": None,
            "dep_time": "2026-05-18T17:00:00+00:00",
            "arr_time": None,
            "baggage": None,
            "inbound": {
                "aircraft_model": None,
                "registration": None,
                "flew": None,
                "predicted_delay_minutes": None,
            },
            "position_lat": None,
            "position_lon": None,
        },
        phase_markers={
            "day_before_fired": True,
            "time_to_leave_fired": False,
            "boarding_fired": False,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": True,  # readout already done
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_flight = _byair_flight(flight_id=12345, dep_gate="B7")
    fake_now = datetime(
        2026, 5, 18, 16, 30, 0, tzinfo=UTC
    )  # past 10-min cadence (last_polled was 15:00)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    reasons = [e["event"]["reason"] for e in events]
    assert "gate_change" in reasons


def _boarding_now_flight(*, flight_id: int = 12345) -> dict:
    """byAir's early flip: status boarding, present-tense detail, ~0 progress,
    no actual departure time (#295, KL1199 at T-59)."""
    raw = _byair_flight(flight_id=flight_id, computed_status="boarding", dep_time=None)
    raw["computed_status_detail"] = "Boarding now"
    raw["computed_phase_progress"] = 0.0546
    return raw


def _boarding_now_snapshot() -> dict:
    snap = _scheduled_snapshot()
    snap["computed_status"] = "boarding"
    snap["computed_status_detail"] = "Boarding now"
    snap["computed_phase_progress"] = 0.0546
    snap["dep_time"] = None
    return snap


def test_boarding_now_before_planned_window_does_not_fire_boarding_started(state_root: Path):
    """#295 — dep 17:00, narrowbody lead 30 → boarding window opens 16:30. A
    "Boarding now" poll at 16:01 (T-59) is byAir's early flip; no alert."""
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T15:50:00Z",  # past the 10-min scheduled cadence
        last_snapshot=_scheduled_snapshot(),
        phase_markers={**_phase_markers(), "day_before_fired": True, "gate_assignment_fired": True},
    )
    write_flight_state(prior)
    write_active_flights([12345])
    fake_now = datetime(2026, 5, 18, 16, 1, 0, tzinfo=UTC)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = _boarding_now_flight()
        events = precheck._run_cycle(now_utc=fake_now)

    reasons = [e["event"]["reason"] for e in events]
    assert "boarding_started" not in reasons
    # The premature label is still persisted; the window gate is on the alert,
    # not on the snapshot.
    assert must(read_flight_state(12345))["last_snapshot"]["computed_status"] == "boarding"


def test_boarding_now_fires_on_first_poll_inside_planned_window(state_root: Path):
    """#295 — the same label at 16:35 (T-25), with the prior "Boarding now"
    snapshot polled at 16:29, one minute before the window opened: the prior
    counts as not boarding at its own poll instant, so this poll is the
    transition even though the raw label never changed."""
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T16:29:00Z",
        last_snapshot=_boarding_now_snapshot(),
        phase_markers={**_phase_markers(), "day_before_fired": True, "gate_assignment_fired": True},
    )
    write_flight_state(prior)
    write_active_flights([12345])
    fake_now = datetime(2026, 5, 18, 16, 35, 0, tzinfo=UTC)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = _boarding_now_flight()
        events = precheck._run_cycle(now_utc=fake_now)

    reasons = [e["event"]["reason"] for e in events]
    assert "boarding_started" in reasons


def test_boarding_now_fires_when_the_departure_advanced_between_polls(state_root: Path):
    """Copilot on #306 — the prior "Boarding now" snapshot (dep 17:00, window
    16:30) was polled at 16:25, before its own window. byAir then advanced the
    departure to 16:50 (window 16:20); the 16:27 poll is real boarding. The
    prior is judged against its own window, so this poll is the transition."""
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T16:25:00Z",
        last_snapshot=_boarding_now_snapshot(),
        phase_markers={**_phase_markers(), "day_before_fired": True, "gate_assignment_fired": True},
    )
    write_flight_state(prior)
    write_active_flights([12345])
    fake_now = datetime(2026, 5, 18, 16, 27, 0, tzinfo=UTC)
    advanced = _boarding_now_flight()
    advanced["depTime"] = "2026-05-18T16:50:00+00:00"

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = advanced
        events = precheck._run_cycle(now_utc=fake_now)

    reasons = [e["event"]["reason"] for e in events]
    assert "boarding_started" in reasons


def _scheduled_snapshot_with_gate(*, dep_gate: str | None) -> dict:
    snap = _scheduled_snapshot()
    snap["dep_gate"] = dep_gate
    return snap


def test_gate_change_suppressed_before_readout_window(state_root: Path):
    """#103 acceptance: a gate present/changing at T−3h emits no notification,
    but the snapshot (new gate) is still written to state."""
    prior = _make_state(
        flight_id=12345,
        # T−3h relative to 17:00 dep; narrowbody window opens at 15:30, so 14:00
        # is well before it. Last polled 30 min earlier to clear the cadence gate.
        last_polled_at="2026-05-18T13:30:00Z",
        last_snapshot=_scheduled_snapshot_with_gate(dep_gate="D3"),
        phase_markers={
            "day_before_fired": True,
            "time_to_leave_fired": False,
            "boarding_fired": False,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": False,
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_flight = _byair_flight(flight_id=12345, dep_gate="D1")  # gate churned D3 → D1
    fake_now = datetime(2026, 5, 18, 14, 0, 0, tzinfo=UTC)  # before window

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    reasons = [e["event"]["reason"] for e in events]
    assert "gate_change" not in reasons
    assert "gate_assignment" not in reasons  # window not open yet
    # State still records the latest gate.
    persisted = must(read_flight_state(12345))
    assert persisted["last_snapshot"]["dep_gate"] == "D1"


def test_gate_assignment_readout_fires_in_window(state_root: Path):
    """#103 acceptance: window opens with a gate present → one gate_assignment
    readout carrying gate + terminal, and the simultaneous gate delta is muted."""
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T15:20:00Z",
        last_snapshot=_scheduled_snapshot_with_gate(dep_gate="D3"),
        phase_markers={
            "day_before_fired": True,
            "time_to_leave_fired": False,
            "boarding_fired": False,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": False,
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    # New gate D6 with terminal "1"; window opens 15:30 (narrowbody), now 15:40.
    fake_flight = _byair_flight(flight_id=12345, dep_gate="D6", dep_terminal="1")
    fake_now = datetime(2026, 5, 18, 15, 40, 0, tzinfo=UTC)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    by_reason = {e["event"]["reason"]: e["event"] for e in events}
    assert "gate_assignment" in by_reason
    assert by_reason["gate_assignment"]["dep_gate"] == "D6"
    assert by_reason["gate_assignment"]["dep_terminal"] == "1"
    assert "gate_change" not in by_reason  # muted on the readout cycle
    # A wake alone is not delivery. The next gate change is released only
    # after this exact notice has a confirmed send acknowledgement.
    persisted = must(read_flight_state(12345))
    assert persisted["phase_markers"]["gate_assignment_fired"] is False
    notice = next(e for e in events if e["event"]["reason"] == "gate_assignment")
    with notification_store(now_utc=fake_now) as delivery:
        assert delivery.confirm([notice["notification_id"]])["stale"] == []
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight(
            flight_id=12345, dep_gate="D7", dep_terminal="1"
        )
        later = precheck._run_cycle(now_utc=fake_now + timedelta(minutes=10))
    assert any(e["event"]["reason"] == "gate_change" for e in later)
    assert not any(e["event"]["reason"] == "gate_assignment" for e in later)
    assert must(read_flight_state(12345))["phase_markers"]["gate_assignment_fired"] is True


def test_gate_assignment_window_resolves_widebody_lead_from_snapshot(state_root: Path):
    """End-to-end: a widebody inbound aircraft resolves a 50-min boarding lead
    through the real precheck path, opening the readout window 20 min earlier
    than the narrowbody default. The readout fires at 15:15 — inside the
    widebody window (opens 15:10) but before a narrowbody flight's window
    (opens 15:30), so firing here proves the precheck resolved the 50-min lead
    from the snapshot, not the 30-min fallback. The top-level-model and
    transoceanic inputs are not yet stamped into the snapshot (#55); the
    inbound-aircraft chain is the path available today."""
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T14:55:00Z",
        last_snapshot=_scheduled_snapshot_with_gate(dep_gate=None),
        phase_markers={
            "day_before_fired": True,
            "time_to_leave_fired": False,
            "boarding_fired": False,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": False,
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_flight = _byair_flight(
        flight_id=12345,
        dep_gate="E16",
        dep_terminal="2",
        inbound={"aircraft_model": "Boeing 777-300ER"},  # widebody → 50-min lead
    )
    fake_now = datetime(2026, 5, 18, 15, 15, 0, tzinfo=UTC)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    by_reason = {e["event"]["reason"]: e["event"] for e in events}
    assert "gate_assignment" in by_reason  # would NOT fire on a 30-min lead at 15:15
    assert by_reason["gate_assignment"]["dep_terminal"] == "2"


def test_readout_cycle_drops_dep_gate_change_but_keeps_arr(state_root: Path):
    """#103: on the readout's own cycle, the redundant DEParture gate_change is
    dropped (the gate_assignment carries the dep gate), but a simultaneous
    ARRival gate change still surfaces — the readout says nothing about arr."""
    prior_snapshot = _scheduled_snapshot()
    prior_snapshot["dep_gate"] = "D1"
    prior_snapshot["arr_gate"] = "A1"
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T15:20:00Z",
        last_snapshot=prior_snapshot,
        phase_markers={
            "day_before_fired": True,
            "time_to_leave_fired": False,
            "boarding_fired": False,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": False,
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    # In-window (window opens 15:30 narrowbody). Dep gate D1→D6 AND arr gate A1→A2
    # in the same poll; the readout fires for the dep gate.
    fake_flight = _byair_flight(flight_id=12345, dep_gate="D6", dep_terminal="1")
    fake_flight["arrGate"] = "A2"
    fake_now = datetime(2026, 5, 18, 15, 40, 0, tzinfo=UTC)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    gate_changes = [e["event"] for e in events if e["event"]["reason"] == "gate_change"]
    sides = {gc["side"] for gc in gate_changes}
    assert sides == {"arr"}, f"expected only the arr gate_change to survive, got {gate_changes}"
    assert any(e["event"]["reason"] == "gate_assignment" for e in events)


def test_gate_change_surfaces_when_readout_never_fired(state_root: Path):
    """#103 regression: a flight already in flight (the gate-readout never fires —
    the window is past and the flight is en_route) must still surface gate moves.
    Suppression is window-based, so an arrival-gate change mid-flight is NOT muted
    forever by gate_assignment_fired staying false."""
    enroute_snapshot = {
        "code": "XX123",
        "computed_status": "en_route",
        "computed_status_detail": "...",
        "computed_phase_progress": None,
        "computed_phase_risk": None,
        "computed_phase_overdue": None,
        "dep_gate": "B7",
        "arr_gate": "G1",
        "dep_terminal": None,
        "arr_terminal": None,
        "dep_time": "2026-05-18T17:00:00+00:00",
        "arr_time": "2026-05-18T20:30:00+00:00",
        "baggage": None,
        "inbound": {
            "aircraft_model": None,
            "registration": None,
            "flew": None,
            "predicted_delay_minutes": None,
        },
        "position_lat": None,
        "position_lon": None,
    }
    prior = _make_state(
        flight_id=12345,
        scheduled_arr_time="2026-05-18T20:30:00+00:00",
        last_polled_at="2026-05-18T19:50:00Z",
        last_snapshot=enroute_snapshot,
        phase_markers={
            "day_before_fired": True,
            "time_to_leave_fired": True,
            "boarding_fired": True,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": False,  # readout never fired (late-tracked)
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    # Arrival gate moves G1 → G5 while en_route, well past the readout window.
    fake_flight = _byair_flight(flight_id=12345, computed_status="en_route", dep_gate="B7")
    fake_flight["arrGate"] = "G5"
    fake_flight["arrTime"] = "2026-05-18T20:30:00+00:00"
    fake_now = datetime(2026, 5, 18, 20, 0, 0, tzinfo=UTC)  # mid-flight, window long past

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    reasons = [e["event"]["reason"] for e in events]
    assert "gate_change" in reasons  # arrival-gate move surfaces, not muted forever
    assert "gate_assignment" not in reasons  # readout never fires for a departed flight


def test_gate_change_surfaces_when_dep_time_unparseable(state_root: Path):
    """#103 regression: a corrupted/unparseable scheduled_dep_time means the
    readout can never fire (no window). gate_change must degrade safely and still
    surface, not be muted forever."""
    prior_snapshot = _scheduled_snapshot()
    prior_snapshot["dep_gate"] = "B25"
    prior = _make_state(
        flight_id=12345,
        scheduled_dep_time="not-a-time",  # unparseable → no readout window
        last_polled_at="2026-05-18T15:00:00Z",
        last_snapshot=prior_snapshot,
        phase_markers={
            "day_before_fired": True,
            "time_to_leave_fired": False,
            "boarding_fired": False,
            "arrival_logistics_fired": False,
            "landed_acknowledged": False,
            "connection_at_risk_fired": False,
            "gate_assignment_fired": False,
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_flight = _byair_flight(flight_id=12345, dep_gate="B7")  # gate moved B25 → B7
    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)

    reasons = [e["event"]["reason"] for e in events]
    assert "gate_change" in reasons  # not suppressed despite the unparseable dep time
    assert "gate_assignment" not in reasons  # no window → readout can't fire


def test_poll_cycle_preserves_calendar_events_ledger(state_root: Path):
    """A poll rewrite must not wipe the reconcile-owned calendar_events ledger.

    The reconcile script (calendar_reconcile.py) writes calendar_events on the
    wake cycle; the precheck rewrites state on every poll. If the rewrite
    dropped the ledger, the boarding/flight event tracking — and the teardown
    tombstone it doubles as — would be lost every ~2 minutes. The ledger must
    survive verbatim through a poll that updates the snapshot.
    """
    ledger = {
        "boarding": {
            "event_id": "evt_boarding_1",
            "calendar_id": "c_byair@group.calendar.google.com",
            "managed": "created",
            "synced_signature": "2026-05-18T16:30:00+00:00/2026-05-18T17:00:00+00:00",
        },
        "flight": {
            "event_id": "evt_flight_1",
            "calendar_id": "c_byair@group.calendar.google.com",
            "managed": "adopted",
            "synced_signature": "2026-05-18T17:00:00+00:00/2026-05-18T20:00:00+00:00",
        },
    }
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T15:00:00Z",
        last_snapshot=_scheduled_snapshot(),
        calendar_events=ledger,
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_flight = _byair_flight(flight_id=12345, dep_gate="B7")  # gate change forces a rewrite
    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        precheck._run_cycle(now_utc=fake_now)

    reloaded = read_flight_state(12345)
    assert reloaded is not None
    assert reloaded["calendar_events"] == ledger


def test_cadence_gating_skips_recent_polls(state_root: Path):
    """A flight polled 1 minute ago shouldn't be re-polled at the 10-min interval."""
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T16:29:00Z",  # 1 min ago
        last_snapshot={
            "code": "XX123",
            "computed_status": "scheduled",
            "computed_status_detail": "...",
            "computed_phase_progress": None,
            "computed_phase_risk": None,
            "computed_phase_overdue": None,
            "dep_gate": None,
            "arr_gate": None,
            "dep_terminal": None,
            "arr_terminal": None,
            "dep_time": "2026-05-18T17:00:00+00:00",
            "arr_time": None,
            "baggage": None,
            "inbound": {
                "aircraft_model": None,
                "registration": None,
                "flew": None,
                "predicted_delay_minutes": None,
            },
            "position_lat": None,
            "position_lon": None,
        },
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        events = precheck._run_cycle(now_utc=fake_now)
        # get_flight must NOT have been called (cadence-gated out)
        assert mock_byair_from_env.return_value.get_flight.call_count == 0
    assert events == []


def test_seeded_state_with_no_snapshot_forces_poll(state_root: Path):
    """sync_tripit seeds last_polled_at=now() + last_snapshot=None. The next
    precheck cycle MUST poll byAir despite the fresh last_polled_at, because
    last_snapshot is the de-facto 'byAir polled successfully' sentinel.

    Regression for jbaruch/nanoclaw-flight-assist#26.
    """
    # dep is 23h 30m after fake_now, so the T-24h day_before threshold has
    # already passed by 30 min — day_before must fire on this forced poll.
    scheduled_dep = "2026-05-19T16:00:00+00:00"
    scheduled_arr = "2026-05-19T19:00:00+00:00"
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T16:29:50Z",  # 10s ago — well within 30-min cadence
        scheduled_dep_time=scheduled_dep,
        scheduled_arr_time=scheduled_arr,
        last_snapshot=None,
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_flight = _byair_flight(flight_id=12345, dep_time=scheduled_dep)
    fake_flight["scheduledDepTime"] = scheduled_dep
    fake_flight["scheduledArrTime"] = scheduled_arr
    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)
        assert mock_byair_from_env.return_value.get_flight.call_count == 1

    reasons = [e["event"]["reason"] for e in events]
    assert "day_before" in reasons
    persisted = must(read_flight_state(12345))
    assert persisted["last_snapshot"] is not None
    assert persisted["phase_markers"]["day_before_fired"] is False
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = fake_flight
        retried = precheck._run_cycle(
            now_utc=fake_now + timedelta(minutes=5), operator_tz_reader=_CountingReader(_CHICAGO)
        )
        assert client.return_value.get_flight.call_count == 1
    retry = next(e for e in retried if e["event"]["reason"] == "day_before")
    with notification_store(now_utc=fake_now + timedelta(minutes=5)) as delivery:
        delivery.confirm([retry["notification_id"]])
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = fake_flight
        after_ack = precheck._run_cycle(now_utc=fake_now + timedelta(minutes=35))
    assert _day_before_events(after_ack) == []
    assert must(read_flight_state(12345))["phase_markers"]["day_before_fired"] is True


def test_wall_clock_budget_defers_remaining_slow_flights(state_root: Path):
    """Many active flights on slow upstreams must not let the cumulative poll
    time exceed the agent-runner's 30s execFile hard-kill (#36).

    Each byAir poll here burns 9 simulated seconds via an injected monotonic
    clock; eight sequential polls would total 72s and trip the kill. The
    wall-clock budget must stop starting new polls partway through and defer
    the rest, leaving their state (and `last_polled_at`) untouched so the
    cadence gate retries them next cycle.
    """
    active_ids = [1, 2, 3, 4, 5, 6, 7, 8]
    write_active_flights(active_ids)

    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        return clock["t"]

    def slow_poll(*, flight_id: int) -> dict:
        clock["t"] += 9.0  # each poll burns 9 simulated seconds
        return _byair_flight(flight_id=flight_id)

    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = slow_poll
        precheck._run_cycle(now_utc=fake_now, monotonic=fake_monotonic)

    polled_count = mock_byair_from_env.return_value.get_flight.call_count
    # The budget must engage: at least one flight polled, at least one deferred.
    assert 1 <= polled_count < len(active_ids)
    # Cumulative simulated poll time stayed under the 30s kill — without the
    # budget all eight polls would total 72s and the cycle would be killed.
    assert clock["t"] < precheck._SCRIPT_KILL_BUDGET_SECONDS
    # Polled flights (the first `polled_count` in index order) wrote state;
    # deferred flights were never touched, so they have no state on disk and
    # their cadence gate fires again next cycle.
    for fid in active_ids[:polled_count]:
        assert read_flight_state(fid) is not None
    for fid in active_ids[polled_count:]:
        assert read_flight_state(fid) is None


# --- #312: the zone-reader reserve applies only while a flight can pay it ---


def _fired_flight(flight_id: int) -> None:
    """A tracked flight due for a poll whose day_before already fired."""
    markers = _phase_markers()
    markers["day_before_fired"] = True
    write_flight_state(
        _make_state(
            flight_id=flight_id,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers=markers,
        )
    )


def _timed_poll(clock: dict, seconds: float):
    def poll(*, flight_id: int) -> dict:
        clock["t"] += seconds
        return _byair_flight(flight_id=flight_id)

    return poll


def test_cycle_with_every_day_before_fired_keeps_the_full_poll_budget(state_root: Path):
    """Nothing can spawn the reader, so nothing is reserved: three 4-second
    polls start at 0, 4 and 8, all inside the 10-second budget. A fixed reader
    reserve would have stopped at 5 and deferred the third."""
    for fid in (1, 2, 3):
        _fired_flight(fid)
    write_active_flights([1, 2, 3])
    clock = {"t": 0.0}
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = _timed_poll(clock, 4.0)
        precheck._run_cycle(
            now_utc=fake_now, monotonic=lambda: clock["t"], operator_tz_reader=reader
        )
    assert mock_byair_from_env.return_value.get_flight.call_count == 3
    assert reader.calls == 0


def test_flight_that_may_spawn_the_reader_starts_before_the_reserve(state_root: Path):
    """A first-seen flight may fire day_before and spawn the reader, so it must
    start before the budget minus the reserve. At that deadline it
    defers to the next cycle rather than risk outliving the kill."""
    _fired_flight(1)
    write_active_flights([1, 99])
    clock = {"t": 0.0}
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = _timed_poll(
            clock, precheck._CYCLE_WALL_CLOCK_BUDGET_SECONDS - precheck._READER_RESERVE_SECONDS
        )
        precheck._run_cycle(
            now_utc=fake_now, monotonic=lambda: clock["t"], operator_tz_reader=reader
        )
    assert mock_byair_from_env.return_value.get_flight.call_count == 1
    assert reader.calls == 0
    assert read_flight_state(99) is None  # deferred, untouched


def test_reserve_drops_once_the_reader_has_run(state_root: Path):
    """The first flight spawns the reader; after that no flight can pay for it
    again, so a later first-seen flight gets the full budget: 3-second polls
    at 0, 3 and 6 all start, the last one past where the reserve would bite."""
    _fired_flight(1)
    write_active_flights([99, 1, 98])
    clock = {"t": 0.0}
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = _timed_poll(clock, 3.0)
        events = precheck._run_cycle(
            now_utc=fake_now, monotonic=lambda: clock["t"], operator_tz_reader=reader
        )
    assert mock_byair_from_env.return_value.get_flight.call_count == 3
    assert reader.calls == 1
    assert len(_day_before_events(events)) == 2  # flights 99 and 98


def test_corrupt_record_still_fails_at_its_own_turn_after_earlier_polls(state_root: Path):
    """The reserve pre-pass reads every record, but a corrupt one must not abort
    the cycle before the flights ahead of it poll: it fails where it always has,
    when its own turn comes."""
    _fired_flight(1)
    (state_root / "flight-7.json").write_text("{not json")
    write_active_flights([1, 7])
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = lambda flight_id: _byair_flight(
            flight_id=flight_id
        )
        with pytest.raises(StateError, match="not valid JSON"):
            precheck._run_cycle(
                now_utc=fake_now,
                monotonic=lambda: 0.0,  # budget clock frozen: flight 7 is always reached
                operator_tz_reader=_CountingReader(_CHICAGO),
            )
    assert must(read_flight_state(1))["last_polled_at"] == "2026-05-18T16:00:00Z"


def test_flight_not_due_for_a_poll_holds_no_reserve(state_root: Path):
    """Copilot on #313: a flight inside its day-before window but inside its
    cadence interval returns before any label is asked for, so it must not
    hold the reserve — which, under the loop's defer-the-rest rule, would also
    defer every flight after it. At t=6 it passes and flight 3 still polls."""
    _fired_flight(1)
    write_flight_state(
        _make_state(
            flight_id=2,
            last_polled_at="2026-05-18T15:59:00Z",  # 1 min ago, 10-min cadence
            last_snapshot=_scheduled_snapshot(),
            phase_markers=_phase_markers(),  # day_before not fired
        )
    )
    _fired_flight(3)
    write_active_flights([1, 2, 3])
    clock = {"t": 0.0}
    reader = _CountingReader(_CHICAGO)
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = _timed_poll(clock, 6.0)
        precheck._run_cycle(
            now_utc=fake_now, monotonic=lambda: clock["t"], operator_tz_reader=reader
        )
    polled = [
        c.kwargs["flight_id"] for c in mock_byair_from_env.return_value.get_flight.call_args_list
    ]
    assert polled == [1, 3]
    assert reader.calls == 0


def test_io_error_on_a_record_still_fails_at_its_own_turn(state_root: Path):
    """Copilot on #313: an OSError from the pre-pass read is treated like a
    corrupt record, so it cannot abort the cycle before earlier flights poll."""
    _fired_flight(1)
    (state_root / "flight-7.json").mkdir()  # read_text() raises IsADirectoryError
    write_active_flights([1, 7])
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = lambda flight_id: _byair_flight(
            flight_id=flight_id
        )
        with pytest.raises(OSError):
            precheck._run_cycle(
                now_utc=fake_now,
                monotonic=lambda: 0.0,
                operator_tz_reader=_CountingReader(_CHICAGO),
            )
    assert must(read_flight_state(1))["last_polled_at"] == "2026-05-18T16:00:00Z"


def test_poll_horizon_skips_flight_departing_beyond_24h(state_root: Path):
    """A seeded flight (no snapshot yet) departing more than 24h out is not
    polled — sync keeps it in the index, but it costs no byAir call until it
    approaches departure (#38). Its state is left untouched, so the cadence
    gate picks it up once it crosses into the horizon.
    """
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T16:00:00Z",
        scheduled_dep_time="2026-05-19T22:00:00+00:00",  # 30h after fake_now
        scheduled_arr_time="2026-05-20T01:00:00+00:00",
        last_snapshot=None,
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        events = precheck._run_cycle(now_utc=fake_now)
        # Beyond the horizon → no byAir poll at all.
        assert mock_byair_from_env.return_value.get_flight.call_count == 0
    assert events == []
    persisted = must(read_flight_state(12345))
    assert persisted["last_snapshot"] is None
    assert persisted["last_polled_at"] == "2026-05-18T16:00:00Z"


def test_poll_horizon_polls_flight_just_inside_24h(state_root: Path):
    """A seeded flight departing within the 24h horizon is polled normally
    (#38) — guards against an off-by-one that would starve in-window flights.
    """
    scheduled_dep = "2026-05-19T15:00:00+00:00"  # 23h after fake_now
    scheduled_arr = "2026-05-19T18:00:00+00:00"
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T16:00:00Z",
        scheduled_dep_time=scheduled_dep,
        scheduled_arr_time=scheduled_arr,
        last_snapshot=None,
    )
    write_flight_state(prior)
    write_active_flights([12345])

    fake_flight = _byair_flight(flight_id=12345, dep_time=scheduled_dep)
    fake_flight["scheduledDepTime"] = scheduled_dep
    fake_flight["scheduledArrTime"] = scheduled_arr
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        precheck._run_cycle(now_utc=fake_now)
        assert mock_byair_from_env.return_value.get_flight.call_count == 1
    persisted = must(read_flight_state(12345))
    assert persisted["last_snapshot"] is not None


# ---------------------------------------------------------------------------
# Script-level (subprocess) test for the JSON contract
# ---------------------------------------------------------------------------


def test_script_emits_single_line_json_with_no_active_flights(tmp_path: Path):
    """Run precheck.py as a subprocess; verify the last-line JSON contract."""
    state = tmp_path / "state" / "flight-assist"
    state.mkdir(parents=True)
    (state / "active-flights.json").write_text(json.dumps({"schema_version": 1, "flight_ids": []}))
    # Put the run in-window so the #147 trip-window gate doesn't short-circuit
    # before the poll path under test. A fail-open travel-db (missing `trips`)
    # is in-window deterministically, with no rot-prone date fixture.
    travel_db = _write_open_travel_db(tmp_path)
    env = {
        "FLIGHT_ASSIST_STATE_DIR": str(state),
        "FLIGHT_ASSIST_TRAVEL_DB": travel_db,
        "BYAIR_MCP_URL": "https://api.byairapp.example/mcp?api_key=test",
        "PATH": "/usr/bin:/bin",
    }
    script = REPO_ROOT / "skills" / "flight-assist" / "precheck.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    last_line = result.stdout.strip().splitlines()[-1]
    payload = json.loads(last_line)
    assert payload == {"wake_agent": False, "data": {"events": []}}


def test_byair_transport_error_degrades_only_that_flight(state_root: Path):
    """A urllib URLError from byair_client should NOT collapse the entire cycle.

    Per `coding-policy: error-handling` "Specific Exceptions" + "Graceful Fallback".
    """
    write_active_flights([12345])
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = urllib.error.URLError(
            "synthetic network failure"
        )
        # _run_cycle must return cleanly (no exception); the URLError is
        # caught at the inner boundary so other flights would still poll.
        events = precheck._run_cycle(now_utc=fake_now)
    assert events == []
    # No state should have been written for this flight (no last_polled_at
    # update, so it retries next cycle)
    assert read_flight_state(12345) is None


def test_poll_failure_ids_reach_the_caller(state_root: Path):
    """#326: a failed poll is reported through `poll_failures` so main() can
    mark the run as failed instead of emitting a healthy-looking empty cycle."""
    write_active_flights([12345])
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    failed: set[int] = set()
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = precheck.ByAirError(
            "session_missing", "initialize response did not include mcp-session-id header"
        )
        events = precheck._run_cycle(now_utc=fake_now, poll_failures=failed)
    assert events == []
    assert failed == {12345}


def test_main_marks_failed_polls_in_payload(state_root: Path, capsys):
    """#326: with a failed poll the payload carries `error` + `poll_failed_ids`,
    so it is no longer byte-identical to a quiet healthy cycle."""

    def fake_cycle(*, now_utc, poll_failures):
        poll_failures.update({222, 111})
        return []

    in_window = type("W", (), {"in_window": True, "reason": "test"})()
    with (
        patch("precheck.evaluate_trip_window", return_value=in_window),
        patch("precheck._run_cycle", side_effect=fake_cycle),
    ):
        assert precheck.main() == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload == {
        "wake_agent": False,
        "data": {"events": [], "error": "byair_poll_failed", "poll_failed_ids": [111, 222]},
    }


def test_main_healthy_quiet_cycle_has_no_error(state_root: Path, capsys):
    in_window = type("W", (), {"in_window": True, "reason": "test"})()
    with (
        patch("precheck.evaluate_trip_window", return_value=in_window),
        patch("precheck._run_cycle", return_value=[]),
    ):
        assert precheck.main() == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload == {"wake_agent": False, "data": {"events": []}}


def test_script_safe_shape_on_byair_misconfig(tmp_path: Path):
    """Missing BYAIR_MCP_URL — script should emit safe-shape JSON, exit 0."""
    state = tmp_path / "state" / "flight-assist"
    state.mkdir(parents=True)
    (state / "active-flights.json").write_text(
        json.dumps({"schema_version": 1, "flight_ids": [12345]})
    )
    env = {
        "FLIGHT_ASSIST_STATE_DIR": str(state),
        # In-window (fail-open travel-db) so the #147 gate lets the run reach
        # the byAir-misconfig path this test exercises.
        "FLIGHT_ASSIST_TRAVEL_DB": _write_open_travel_db(tmp_path),
        # BYAIR_MCP_URL deliberately unset
        "PATH": "/usr/bin:/bin",
    }
    script = REPO_ROOT / "skills" / "flight-assist" / "precheck.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    # The outer-boundary contract: exit 0 (don't break the scheduler),
    # but emit safe-shape JSON with no events. Stderr carries the
    # traceback for debug.
    assert result.returncode == 0
    last_line = result.stdout.strip().splitlines()[-1]
    payload = json.loads(last_line)
    assert payload["wake_agent"] is False
    assert "BYAIR_MCP_URL" in result.stderr or "precheck_exception" in last_line


# ---------------------------------------------------------------------------
# Connection-risk integration
# ---------------------------------------------------------------------------


def test_connection_risk_pass_queues_without_claiming_delivery(state_root: Path):
    """Two-leg trip with tight transfer: cycle should emit connection_at_risk
    and flip the leg-2 marker so the next cycle does not re-fire."""
    leg1 = _make_state(
        flight_id=1,
        last_polled_at="2026-05-18T16:29:30Z",
        trip_id=999,
        scheduled_dep_time="2026-05-18T17:00:00+00:00",
        scheduled_arr_time="2026-05-18T19:00:00+00:00",
        dep_airport_id=20,
        arr_airport_id=28,
        last_snapshot={
            "code": "AA100",
            "computed_status": "departed",
            "computed_status_detail": "...",
            "computed_phase_progress": None,
            "computed_phase_risk": None,
            "computed_phase_overdue": None,
            "dep_gate": None,
            "arr_gate": None,
            "dep_terminal": None,
            "arr_terminal": None,
            "dep_time": "2026-05-18T17:00:00+00:00",
            "arr_time": "2026-05-18T19:30:00+00:00",  # +30 min delay
            "baggage": None,
            "inbound": {
                "aircraft_model": None,
                "registration": None,
                "flew": None,
                "predicted_delay_minutes": None,
            },
            "position_lat": None,
            "position_lon": None,
        },
    )
    leg2 = _make_state(
        flight_id=2,
        last_polled_at="2026-05-18T16:29:30Z",
        trip_id=999,
        code="AA200",
        scheduled_dep_time="2026-05-18T20:00:00+00:00",  # 30 min from projected arr
        scheduled_arr_time="2026-05-18T22:00:00+00:00",
        dep_airport_id=28,
        arr_airport_id=40,
        last_snapshot=_scheduled_snapshot(code="AA200"),
    )
    write_flight_state(leg1)
    write_flight_state(leg2)
    write_active_flights([1, 2])

    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env"):
        # Both flights have last_polled_at within cadence — get_flight not called
        events = precheck._run_cycle(now_utc=fake_now)

    risk_events = [e for e in events if e["event"]["reason"] == "connection_at_risk"]
    assert len(risk_events) == 1
    assert risk_events[0]["flight_id"] == 2
    assert risk_events[0]["event"]["transfer_minutes_remaining"] == 30
    assert risk_events[0]["event"]["min_transfer_minutes"] == 45

    # A wake changes only the delivery retry deadline, never the phase flag.
    leg2_after = must(read_flight_state(2))
    assert leg2_after["phase_markers"]["connection_at_risk_fired"] is False

    with patch("precheck.ByAirClient.from_env"):
        events_second = precheck._run_cycle(now_utc=fake_now)
    second_risks = [e for e in events_second if e["event"]["reason"] == "connection_at_risk"]
    assert second_risks == []


def test_connection_risk_excludes_removed_upstream_flights(state_root: Path):
    """A flight that emits removed_upstream this cycle must not also fuel
    a connection_at_risk derived from its now-stale on-disk snapshot."""
    from byair_client import ByAirError

    leg1 = _make_state(
        flight_id=1,
        last_polled_at="2026-05-18T16:00:00Z",  # 30 min ago — past 5-min cadence
        trip_id=999,
        scheduled_dep_time="2026-05-18T17:00:00+00:00",
        scheduled_arr_time="2026-05-18T19:00:00+00:00",
        dep_airport_id=20,
        arr_airport_id=28,
        last_snapshot={
            "code": "AA100",
            "computed_status": "departed",
            "computed_status_detail": "...",
            "computed_phase_progress": None,
            "computed_phase_risk": None,
            "computed_phase_overdue": None,
            "dep_gate": None,
            "arr_gate": None,
            "dep_terminal": None,
            "arr_terminal": None,
            "dep_time": "2026-05-18T17:00:00+00:00",
            "arr_time": "2026-05-18T19:30:00+00:00",
            "baggage": None,
            "inbound": {
                "aircraft_model": None,
                "registration": None,
                "flew": None,
                "predicted_delay_minutes": None,
            },
            "position_lat": None,
            "position_lon": None,
        },
    )
    leg2 = _make_state(
        flight_id=2,
        last_polled_at="2026-05-18T16:00:00Z",  # 30 min ago — past cadence
        trip_id=999,
        code="AA200",
        scheduled_dep_time="2026-05-18T20:00:00+00:00",
        scheduled_arr_time="2026-05-18T22:00:00+00:00",
        dep_airport_id=28,
        arr_airport_id=40,
        last_snapshot=None,
    )
    write_flight_state(leg1)
    write_flight_state(leg2)
    write_active_flights([1, 2])

    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    # Both flights' polls return not_found upstream — their stale state
    # must not feed the connection-risk pass even though on-disk it
    # would otherwise emit a tight-connection alert.
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = ByAirError(
            "not_found", "Flight not found"
        )
        events = precheck._run_cycle(now_utc=fake_now)

    # removed_upstream fires for both flights (both got 404)
    removed_reasons = [e for e in events if e["event"]["reason"] == "removed_upstream"]
    assert {e["flight_id"] for e in removed_reasons} == {1, 2}

    # No connection_at_risk — both legs were removed upstream this cycle
    assert not any(e["event"]["reason"] == "connection_at_risk" for e in events)


def test_connection_risk_excludes_poll_failed_flights(state_root: Path):
    """A flight whose poll attempted but failed (transport error) this cycle
    is unverified and must not contribute to a derived connection_at_risk."""
    leg1 = _make_state(
        flight_id=1,
        last_polled_at="2026-05-18T16:00:00Z",  # past 5-min cadence
        trip_id=999,
        scheduled_dep_time="2026-05-18T17:00:00+00:00",
        scheduled_arr_time="2026-05-18T19:00:00+00:00",
        dep_airport_id=20,
        arr_airport_id=28,
        last_snapshot={
            "code": "AA100",
            "computed_status": "departed",
            "computed_status_detail": "...",
            "computed_phase_progress": None,
            "computed_phase_risk": None,
            "computed_phase_overdue": None,
            "dep_gate": None,
            "arr_gate": None,
            "dep_terminal": None,
            "arr_terminal": None,
            "dep_time": "2026-05-18T17:00:00+00:00",
            "arr_time": "2026-05-18T19:30:00+00:00",
            "baggage": None,
            "inbound": {
                "aircraft_model": None,
                "registration": None,
                "flew": None,
                "predicted_delay_minutes": None,
            },
            "position_lat": None,
            "position_lon": None,
        },
    )
    leg2 = _make_state(
        flight_id=2,
        last_polled_at="2026-05-18T16:00:00Z",
        trip_id=999,
        code="AA200",
        scheduled_dep_time="2026-05-18T20:00:00+00:00",
        scheduled_arr_time="2026-05-18T22:00:00+00:00",
        dep_airport_id=28,
        arr_airport_id=40,
        last_snapshot=None,
    )
    write_flight_state(leg1)
    write_flight_state(leg2)
    write_active_flights([1, 2])

    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    # Both polls fail with URLError — neither was verified this cycle.
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = urllib.error.URLError(
            "synthetic network failure"
        )
        events = precheck._run_cycle(now_utc=fake_now)

    # No removed_upstream (the failures weren't 404s) and no
    # connection_at_risk (snapshots unverified this cycle).
    assert not any(e["event"]["reason"] == "connection_at_risk" for e in events)
    assert not any(e["event"]["reason"] == "removed_upstream" for e in events)


def test_connection_risk_honors_config_override(state_root: Path):
    """config.json's min_transfer_minutes overrides the default."""
    from state import write_config

    write_config({"min_transfer_minutes": 20})

    leg1 = _make_state(
        flight_id=1,
        last_polled_at="2026-05-18T16:29:30Z",
        trip_id=999,
        scheduled_dep_time="2026-05-18T17:00:00+00:00",
        scheduled_arr_time="2026-05-18T19:00:00+00:00",
        dep_airport_id=20,
        arr_airport_id=28,
        last_snapshot={
            "code": "AA100",
            "computed_status": "departed",
            "computed_status_detail": "...",
            "computed_phase_progress": None,
            "computed_phase_risk": None,
            "computed_phase_overdue": None,
            "dep_gate": None,
            "arr_gate": None,
            "dep_terminal": None,
            "arr_terminal": None,
            "dep_time": "2026-05-18T17:00:00+00:00",
            "arr_time": "2026-05-18T19:30:00+00:00",
            "baggage": None,
            "inbound": {
                "aircraft_model": None,
                "registration": None,
                "flew": None,
                "predicted_delay_minutes": None,
            },
            "position_lat": None,
            "position_lon": None,
        },
    )
    leg2 = _make_state(
        flight_id=2,
        last_polled_at="2026-05-18T16:29:30Z",
        trip_id=999,
        code="AA200",
        scheduled_dep_time="2026-05-18T20:00:00+00:00",  # 30 min — above 20 override
        scheduled_arr_time="2026-05-18T22:00:00+00:00",
        dep_airport_id=28,
        arr_airport_id=40,
        last_snapshot=_scheduled_snapshot(code="AA200"),
    )
    write_flight_state(leg1)
    write_flight_state(leg2)
    write_active_flights([1, 2])

    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env"):
        events = precheck._run_cycle(now_utc=fake_now)
    assert not any(e["event"]["reason"] == "connection_at_risk" for e in events)


def test_connection_risk_excludes_budget_deferred_flights(state_root: Path):
    """A flight deferred because the wall-clock budget elapsed is unverified
    this cycle and must not feed a derived connection_at_risk — same exclusion
    as a poll-failed flight (#36).

    A decoy first-cycle flight (id 9) burns the entire budget on its poll, so
    both legs of the trip-999 transfer are deferred before they're reached.
    Their tight-transfer on-disk state is identical to the fixture in
    `test_connection_risk_pass_fires_and_persists_marker` (which fires when the
    legs are eligible), so the only reason no risk fires here is the deferral.
    The legs' state — including `last_polled_at` and the not-yet-fired marker —
    must be left untouched for the next cycle.
    """
    leg1 = _make_state(
        flight_id=1,
        last_polled_at="2026-05-18T16:29:30Z",
        trip_id=999,
        scheduled_dep_time="2026-05-18T17:00:00+00:00",
        scheduled_arr_time="2026-05-18T19:00:00+00:00",
        dep_airport_id=20,
        arr_airport_id=28,
        last_snapshot={
            "code": "AA100",
            "computed_status": "departed",
            "computed_status_detail": "...",
            "computed_phase_progress": None,
            "computed_phase_risk": None,
            "computed_phase_overdue": None,
            "dep_gate": None,
            "arr_gate": None,
            "dep_terminal": None,
            "arr_terminal": None,
            "dep_time": "2026-05-18T17:00:00+00:00",
            "arr_time": "2026-05-18T19:30:00+00:00",  # +30 min delay
            "baggage": None,
            "inbound": {
                "aircraft_model": None,
                "registration": None,
                "flew": None,
                "predicted_delay_minutes": None,
            },
            "position_lat": None,
            "position_lon": None,
        },
    )
    leg2 = _make_state(
        flight_id=2,
        last_polled_at="2026-05-18T16:29:30Z",
        trip_id=999,
        code="AA200",
        scheduled_dep_time="2026-05-18T20:00:00+00:00",  # 30 min from projected arr
        scheduled_arr_time="2026-05-18T22:00:00+00:00",
        dep_airport_id=28,
        arr_airport_id=40,
        last_snapshot=_scheduled_snapshot(code="AA200"),
    )
    write_flight_state(leg1)
    write_flight_state(leg2)
    # Decoy (id 9) is first in the index and first-cycle (no prior state), so
    # it polls and exhausts the budget before either leg is reached.
    write_active_flights([9, 1, 2])

    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        return clock["t"]

    def slow_poll(*, flight_id: int) -> dict:
        clock["t"] += 25.0  # a single poll exhausts the wall-clock budget
        return _byair_flight(flight_id=flight_id)

    fake_now = datetime(2026, 5, 18, 16, 30, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = slow_poll
        events = precheck._run_cycle(now_utc=fake_now, monotonic=fake_monotonic)

    # Only the decoy was polled; both trip-999 legs hit the budget and deferred.
    assert mock_byair_from_env.return_value.get_flight.call_count == 1
    # Deferred legs are excluded from the risk pass → no connection_at_risk.
    assert not any(e["event"]["reason"] == "connection_at_risk" for e in events)
    # Both legs untouched: last_polled_at unchanged, marker not flipped.
    for fid in (1, 2):
        after = must(read_flight_state(fid))
        assert after["last_polled_at"] == "2026-05-18T16:29:30Z"
        assert after["phase_markers"]["connection_at_risk_fired"] is False


def test_connection_risk_fires_when_leg2_is_beyond_poll_horizon(state_root: Path):
    """The 24h poll horizon (#38) must NOT suppress a connection_at_risk for a
    leg-2 that sits just past the horizon while leg-1 is imminent.

    leg-1 departs within 24h (polled), leg-2 departs ~26.5h out (horizon-
    skipped, never polled, last_snapshot stays None). The transfer is tight
    (30 min < 45). detect_connection_risks reads only leg-2's seeded
    scheduled_dep_time / dep_airport_id / marker — none of which polling
    refreshes — and gates leg-1 on its own 24h lookahead using leg-1's live
    snapshot, so the alert still fires. This guards against a regression that
    would exclude horizon-skipped flights from the cross-flight pass.
    """
    leg1 = _make_state(
        flight_id=1,
        last_polled_at="2026-05-18T15:00:00Z",
        trip_id=999,
        scheduled_dep_time="2026-05-19T15:00:00+00:00",  # 23h out — inside horizon
        scheduled_arr_time="2026-05-19T18:00:00+00:00",
        dep_airport_id=20,
        arr_airport_id=28,
        last_snapshot=None,  # seeded; forces a poll this cycle
    )
    leg2 = _make_state(
        flight_id=2,
        last_polled_at="2026-05-18T15:00:00Z",
        trip_id=999,
        code="AA200",
        scheduled_dep_time="2026-05-19T18:30:00+00:00",  # 26.5h out — beyond horizon
        scheduled_arr_time="2026-05-19T21:00:00+00:00",
        dep_airport_id=28,
        arr_airport_id=40,
        last_snapshot=None,
    )
    write_flight_state(leg1)
    write_flight_state(leg2)
    write_active_flights([1, 2])

    fake_flight = _byair_flight(flight_id=1)
    fake_flight["scheduledDepTime"] = "2026-05-19T15:00:00+00:00"
    fake_flight["scheduledArrTime"] = "2026-05-19T18:00:00+00:00"
    fake_now = datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.return_value = fake_flight
        events = precheck._run_cycle(now_utc=fake_now)
        # leg-1 polled, leg-2 horizon-skipped → exactly one byAir call.
        assert mock_byair_from_env.return_value.get_flight.call_count == 1

    risk_events = [e for e in events if e["event"]["reason"] == "connection_at_risk"]
    assert len(risk_events) == 1
    assert risk_events[0]["flight_id"] == 2
    assert risk_events[0]["event"]["transfer_minutes_remaining"] == 30
    # Leg 2 remains unnotified until a real send is acknowledged.
    leg2_after = must(read_flight_state(2))
    assert leg2_after["phase_markers"]["connection_at_risk_fired"] is False
    assert leg2_after["last_snapshot"] is None


def test_the_origin_trusts_a_flight_polled_earlier_in_the_cycle(state_root: Path, monkeypatch):
    """#337 review: when the time-to-leave origin resolves, a flight the loop
    already polled this cycle counts on its fresh, live times."""
    markers = _phase_markers()
    markers["day_before_fired"] = True
    markers["time_to_leave_fired"] = True  # flight 2 is the one that asks
    write_flight_state(
        _make_state(
            flight_id=1,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers=markers,
        )
    )
    _fired_flight(2)
    write_active_flights([1, 2])
    seen: list = []

    def home(address, *, now, transports):
        seen.extend(transports)
        return "12 Example St"

    monkeypatch.setattr(precheck, "resolve_effective_home", home)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: _NoRouteMaps())

    def flight(flight_id):
        raw = _byair_flight(
            flight_id=flight_id,
            dep_time="2026-05-18T12:30:00+00:00" if flight_id == 1 else "2026-05-18T17:00:00+00:00",
        )
        raw["depAirport"] = {"id": 20, "code": "BNA", "name": "Nashville"}
        raw["arrAirport"] = {"id": 28, "code": "LGA", "name": "LaGuardia"}
        return raw

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = lambda flight_id: flight(
            flight_id
        )
        precheck._run_cycle(
            now_utc=datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC),
            operator_tz_reader=_CountingReader(_CHICAGO),
        )
    departs = sorted(t.departs for t in seen)
    assert datetime(2026, 5, 18, 12, 30, tzinfo=UTC) in departs


def test_a_later_flight_byair_drops_never_reaches_the_origin(state_root: Path, monkeypatch):
    """#337 review: flight 1 resolves the origin before flight 2, due this cycle
    and higher in the loop, answers 404. Flight 2's stored snapshot is not live
    state when the origin freezes, so it never places him."""
    _fired_flight(1)  # due, and the one that asks for the origin
    markers = _phase_markers()
    markers["day_before_fired"] = True
    markers["time_to_leave_fired"] = True
    write_flight_state(
        _make_state(
            flight_id=2,
            last_polled_at="2026-05-18T15:00:00Z",
            scheduled_dep_time="2026-05-18T19:00:00+00:00",
            scheduled_arr_time="2026-05-18T21:00:00+00:00",
            last_snapshot={
                **_scheduled_snapshot(),
                "dep_airport_code": "LGA",
                "arr_airport_code": "BNA",
            },
            phase_markers=markers,
        )
    )
    write_active_flights([1, 2])
    seen: list = []

    def home(address, *, now, transports):
        seen.extend(transports)
        return "12 Example St"

    monkeypatch.setattr(precheck, "resolve_effective_home", home)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: _NoRouteMaps())

    def flight(flight_id):
        if flight_id == 2:
            raise precheck.ByAirError("not_found", "flight 2 is no longer tracked")
        raw = _byair_flight(flight_id=1)
        raw["depAirport"] = {"id": 20, "code": "BNA", "name": "Nashville"}
        raw["arrAirport"] = {"id": 28, "code": "LGA", "name": "LaGuardia"}
        return raw

    with patch("precheck.ByAirClient.from_env") as mock_byair_from_env:
        mock_byair_from_env.return_value.get_flight.side_effect = lambda flight_id: flight(
            flight_id
        )
        events = precheck._run_cycle(
            now_utc=datetime(2026, 5, 18, 16, 0, 0, tzinfo=UTC),
            operator_tz_reader=_CountingReader(_CHICAGO),
        )
    removed = next(e for e in events if e["flight_id"] == 2)
    assert removed["event"] == {"reason": "removed_upstream"}
    assert isinstance(removed["notification_id"], str)
    assert seen and all(t.origin != "LGA" for t in seen)


class _NoRouteMaps:
    """A maps client whose every route fails, after the origin is asked for."""

    def travel_time(self, *, origin, destination):
        raise precheck.MapsError("ZERO_RESULTS", "no route")


def test_undelivered_boarding_retries_while_boarding_continues(state_root):
    markers = _phase_markers()
    markers.update(day_before_fired=True, gate_assignment_fired=True, time_to_leave_fired=True)
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers=markers,
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 31, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _boarding_now_flight()
        first = precheck._run_cycle(now_utc=now)
        first_boarding = next(e for e in first if e["event"]["reason"] == "boarding_started")
        retry = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
    retry_boarding = next(e for e in retry if e["event"]["reason"] == "boarding_started")
    assert first_boarding["notification_id"] == retry_boarding["notification_id"]
    assert must(read_flight_state(12345))["phase_markers"]["boarding_fired"] is False
    with notification_store(now_utc=now + timedelta(minutes=5)) as delivery:
        delivery.confirm([retry_boarding["notification_id"]])
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _boarding_now_flight()
        assert not any(
            e["event"]["reason"] == "boarding_started"
            for e in precheck._run_cycle(now_utc=now + timedelta(minutes=10))
        )
    assert must(read_flight_state(12345))["phase_markers"]["boarding_fired"] is True


def test_legacy_consumed_boarding_is_not_replayed_or_imported_as_a_receipt(state_root):
    markers = {name: True for name in _phase_markers()}
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers=markers,
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 31, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _boarding_now_flight()
        events = precheck._run_cycle(now_utc=now)
    assert not any(event["event"]["reason"] == "boarding_started" for event in events)
    assert must(read_flight_state(12345))["phase_markers"] == markers
    with notification_store(now_utc=now) as store:
        assert store.confirmed_markers(12345) == set()


def test_snapshot_write_failure_keeps_the_notice_for_the_next_owner_run(state_root):
    prior = _make_state(
        flight_id=12345,
        last_polled_at="2026-05-18T15:00:00Z",
        last_snapshot=_scheduled_snapshot(),
        phase_markers=_phase_markers(),
    )
    write_flight_state(prior)
    before = must(read_flight_state(12345))
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 31, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _boarding_now_flight()
        with patch("precheck.write_flight_state", side_effect=OSError("disk unavailable")):
            with pytest.raises(OSError, match="disk unavailable"):
                precheck._run_cycle(now_utc=now)
        assert read_flight_state(12345) == before
        with notification_store(now_utc=now) as store:
            pending = next(
                row
                for row in store.data["notices"].values()
                if row["event"]["reason"] == "boarding_started"
            )
            identity = pending["id"]
            assert pending["confirmed_at"] is None
        restarted = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
    notice = next(event for event in restarted if event["event"]["reason"] == "boarding_started")
    assert notice["notification_id"] == identity
    assert must(read_flight_state(12345))["phase_markers"]["boarding_fired"] is False


@pytest.mark.parametrize("later_minutes", [28, 40])
def test_pending_inbound_prediction_retries_only_the_exact_live_estimate(state_root, later_minutes):
    markers = _phase_markers()
    markers.update(day_before_fired=True, gate_assignment_fired=True, time_to_leave_fired=True)
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers=markers,
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight(
            inbound={"predicted_delay": {"delay_minutes": 25}}
        )
        first = precheck._run_cycle(now_utc=now)
        old = next(e for e in first if e["event"]["reason"] == "inbound_delay_predicted")
        assert old["event"]["predicted_time"] == "2026-05-18T17:25:00+00:00"
        client.return_value.get_flight.return_value = _byair_flight(
            inbound={"predicted_delay": {"delay_minutes": later_minutes}}
        )
        retry = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
        again = precheck._run_cycle(now_utc=now + timedelta(minutes=10))
    predictions = [e for e in retry if e["event"]["reason"] == "inbound_delay_predicted"]
    assert len(predictions) == 1
    assert predictions[0]["event"]["delay_minutes"] == later_minutes
    expected_departure = datetime(2026, 5, 18, 17, tzinfo=UTC) + timedelta(minutes=later_minutes)
    assert predictions[0]["event"]["predicted_time"] == expected_departure.isoformat()
    assert predictions[0]["notification_id"] != old["notification_id"]
    assert [e for e in again if e["event"]["reason"] == "inbound_delay_predicted"] == predictions
    with notification_store(now_utc=now + timedelta(minutes=10)) as store:
        assert store.confirm([old["notification_id"]])["stale"] == [old["notification_id"]]


@pytest.mark.parametrize("later_minutes,expected", [(10, 10), (0, None)])
def test_pending_inbound_retraction_refreshes_its_exact_cleared_estimate(
    state_root, later_minutes, expected
):
    markers = _phase_markers()
    markers.update(day_before_fired=True, gate_assignment_fired=True, time_to_leave_fired=True)
    snapshot = _scheduled_snapshot()
    snapshot["inbound"]["predicted_delay_minutes"] = 95
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=snapshot,
            phase_markers=markers,
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight(
            inbound={"predicted_delay": {"delay_minutes": 5}}
        )
        first = precheck._run_cycle(now_utc=now)
        old = next(e for e in first if e["event"]["reason"] == "inbound_delay_retracted")
        client.return_value.get_flight.return_value = _byair_flight(
            inbound={"predicted_delay": {"delay_minutes": later_minutes}}
        )
        retry = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
    retractions = [e for e in retry if e["event"]["reason"] == "inbound_delay_retracted"]
    assert len(retractions) == 1
    assert retractions[0]["event"]["new_delay_minutes"] == expected
    assert retractions[0]["event"]["prev_delay_minutes"] == 95
    assert retractions[0]["notification_id"] != old["notification_id"]
    with notification_store(now_utc=now + timedelta(minutes=5)) as store:
        assert store.confirm([old["notification_id"]])["stale"] == [old["notification_id"]]


@pytest.mark.parametrize(
    "later_time,minutes",
    [
        ("2026-05-18T17:40:00+00:00", 40),
        ("2026-05-18T17:20:00+00:00", 20),
        ("2026-05-18T17:00:00+00:00", None),
    ],
)
def test_pending_delay_uses_its_undelivered_baseline_after_small_drift(
    state_root, later_time, minutes
):
    snapshot = _scheduled_snapshot()
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=snapshot,
            phase_markers={name: True for name in _phase_markers()},
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight(
            dep_time="2026-05-18T17:30:00+00:00"
        )
        first = precheck._run_cycle(now_utc=now)
        old = next(e for e in first if e["event"]["reason"] == "delay")
        client.return_value.get_flight.return_value = _byair_flight(dep_time=later_time)
        retry = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
    delays = [e for e in retry if e["event"]["reason"] == "delay"]
    if minutes is None:
        assert delays == []
    else:
        assert len(delays) == 1
        assert delays[0]["event"]["delay_minutes"] == minutes
        assert delays[0]["event"]["new_dep_time"] == later_time
    with notification_store(now_utc=now + timedelta(minutes=5)) as store:
        assert store.confirm([old["notification_id"]])["stale"] == [old["notification_id"]]


@pytest.mark.parametrize("baggage", ["5", None])
def test_pending_carousel_refreshes_before_delivery_or_retracts_missing_data(state_root, baggage):
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers={name: True for name in _phase_markers()},
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight(baggage="3")
        old = next(
            e
            for e in precheck._run_cycle(now_utc=now)
            if e["event"]["reason"] == "carousel_revealed"
        )
        client.return_value.get_flight.return_value = _byair_flight(baggage=baggage)
        retry = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
    carousels = [e for e in retry if e["event"]["reason"] == "carousel_revealed"]
    assert [e["event"]["baggage"] for e in carousels] == ([] if baggage is None else [baggage])
    with notification_store(now_utc=now + timedelta(minutes=5)) as store:
        assert store.confirm([old["notification_id"]])["stale"] == [old["notification_id"]]


@pytest.mark.parametrize("gate", ["C3", "A1"])
def test_pending_gate_changes_track_each_side_through_missing_values(state_root, gate):
    snapshot = {**_scheduled_snapshot(), "dep_gate": "A1", "arr_gate": "A2"}
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=snapshot,
            phase_markers={name: True for name in _phase_markers()},
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight()
        first = precheck._run_cycle(now_utc=now)
        old = [e for e in first if e["event"]["reason"] == "gate_change"]
        assert len(old) == 2
        raw = _byair_flight(dep_gate=gate)
        raw["arrGate"] = "D4"
        client.return_value.get_flight.return_value = raw
        retry = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
    changes = [e["event"] for e in retry if e["event"]["reason"] == "gate_change"]
    expected = [{"reason": "gate_change", "side": "arr", "from": "A2", "to": "D4"}]
    if gate != "A1":
        expected.append({"reason": "gate_change", "side": "dep", "from": "A1", "to": gate})
    assert sorted(changes, key=lambda e: e["side"]) == sorted(expected, key=lambda e: e["side"])
    with notification_store(now_utc=now + timedelta(minutes=5)) as store:
        assert store.confirm([e["notification_id"] for e in old])["stale"] == [
            e["notification_id"] for e in old
        ]


@pytest.mark.parametrize("history", ["none", "forecast", "cleared"])
def test_inbound_all_clear_refers_only_to_the_last_delivered_forecast(state_root, history):
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers={name: True for name in _phase_markers()},
        )
    )
    write_active_flights([12345])
    now = datetime(2026, 5, 18, 16, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _byair_flight(
            computed_status="check_in_open", inbound={"predicted_delay": {"delay_minutes": 25}}
        )
        first = precheck._run_cycle(now_utc=now)
        first_prediction = next(
            e for e in first if e["event"]["reason"] == "inbound_delay_predicted"
        )
        if history != "none":
            with notification_store(now_utc=now) as store:
                store.confirm([first_prediction["notification_id"]])
        if history == "cleared":
            client.return_value.get_flight.return_value = _byair_flight(
                computed_status="check_in_open", inbound={"predicted_delay": {"delay_minutes": 0}}
            )
            cleared = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
            notice = next(e for e in cleared if e["event"]["reason"] == "inbound_delay_retracted")
            with notification_store(now_utc=now + timedelta(minutes=5)) as store:
                store.confirm([notice["notification_id"]])
        client.return_value.get_flight.return_value = _byair_flight(
            computed_status="check_in_open", inbound={"predicted_delay": {"delay_minutes": 40}}
        )
        changed = precheck._run_cycle(now_utc=now + timedelta(minutes=10))
        pending = next(e for e in changed if e["event"]["reason"] == "inbound_delay_predicted")
        client.return_value.get_flight.return_value = _byair_flight(
            computed_status="check_in_open", inbound={"predicted_delay": {"delay_minutes": 0}}
        )
        recovered = precheck._run_cycle(now_utc=now + timedelta(minutes=15))
    notices = [e for e in recovered if e["event"]["reason"] == "inbound_delay_retracted"]
    if history == "forecast":
        assert len(notices) == 1
        assert notices[0]["event"]["prev_delay_minutes"] == 25
        assert notices[0]["event"]["new_delay_minutes"] is None
    else:
        assert notices == []
    with notification_store(now_utc=now + timedelta(minutes=15)) as store:
        assert store.confirm([pending["notification_id"]])["stale"] == [pending["notification_id"]]


@pytest.mark.parametrize("recovers", [True, False])
@pytest.mark.parametrize("duplicate_index", [True, False])
def test_pending_removal_notice_follows_the_next_live_source_result(
    state_root, recovers, duplicate_index
):
    write_flight_state(
        _make_state(
            flight_id=12345,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers={name: True for name in _phase_markers()},
        )
    )
    write_active_flights([12345, 12345] if duplicate_index else [12345])
    now = datetime(2026, 5, 18, 16, 0, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.side_effect = precheck.ByAirError("not_found", "missing")
        first = precheck._run_cycle(now_utc=now)
        removed = next(e for e in first if e["event"]["reason"] == "removed_upstream")
        if recovers:
            client.return_value.get_flight.side_effect = None
            client.return_value.get_flight.return_value = _byair_flight()
        retry = precheck._run_cycle(now_utc=now + timedelta(minutes=5))
        assert client.return_value.get_flight.call_count == 2
    notices = [e for e in retry if e["event"]["reason"] == "removed_upstream"]
    if recovers:
        assert notices == []
        with notification_store(now_utc=now + timedelta(minutes=5)) as store:
            assert store.confirm([removed["notification_id"]])["stale"] == [
                removed["notification_id"]
            ]
    else:
        assert notices == [removed]


# ---------------------------------------------------------------------------
# #349: _process_flight GPS presence via get_airport + current-location
# ---------------------------------------------------------------------------

# Live-sampled BNA coordinates from tests/test_byair_client.py BNA_AIRPORT
# (`byair_get_airport(98)`). Nested get_flight.depAirport fixtures do not
# carry lat/lon; presence must resolve through get_airport.
_BNA_AIRPORT = {
    "id": 98,
    "name": "Nashville International Airport",
    "code": "BNA",
    "lat": 36.125247,
    "lon": -86.677102,
}
_BNA_LAT = 36.125247
_BNA_LON = -86.677102
_NASHVILLE_DOWNTOWN_LAT = 36.1627
_NASHVILLE_DOWNTOWN_LON = -86.7816


class _ZeroTravelMaps:
    def travel_time(self, *, origin, destination):
        return type("TravelTime", (), {"in_traffic_seconds": 0, "duration_seconds": 0})()


class _FixedTravelMaps:
    """Maps stub answering `seconds`; with `clock`, each query costs `cost` s."""

    def __init__(self, seconds: int, *, clock: dict | None = None, cost: float = 0.0):
        self._seconds = seconds
        self._clock = clock
        self._cost = cost

    def travel_time(self, *, origin, destination):
        if self._clock is not None:
            self._clock["t"] += self._cost
        return type(
            "TravelTime",
            (),
            {"in_traffic_seconds": self._seconds, "duration_seconds": self._seconds},
        )()


def _bna_flight(**overrides) -> dict:
    raw = _byair_flight(**overrides)
    raw["depAirport"] = {
        "id": 98,
        "code": "BNA",
        "name": "Nashville International Airport",
    }
    return raw


def _seed_leave_by_flight(
    *,
    last_snapshot: dict | None = None,
    last_polled_at: str = "2026-05-18T15:00:00Z",
    flight_id: int = 12345,
    active: list[int] | None = None,
    time_to_leave_fired: bool = False,
) -> None:
    markers = _phase_markers()
    markers["day_before_fired"] = True
    markers["time_to_leave_fired"] = time_to_leave_fired
    snapshot = last_snapshot if last_snapshot is not None else _scheduled_snapshot()
    write_flight_state(
        _make_state(
            flight_id=flight_id,
            dep_airport_id=98,
            last_polled_at=last_polled_at,
            last_snapshot=snapshot,
            phase_markers=markers,
        )
    )
    write_active_flights(active if active is not None else [flight_id])
    write_config({"home_address": "1 Example Street, Nashville, TN"})


def _run_leave_by_cycle(now, *, gps=None, airport=_BNA_AIRPORT, monkeypatch, state_root):
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: _ZeroTravelMaps())
    if gps is not None:
        _write_current_location(
            state_root,
            latitude=gps[0],
            longitude=gps[1],
            captured_at=gps[2],
        )
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight()
        client.return_value.get_airport.return_value = airport
        events = precheck._run_cycle(now_utc=now)
    return events, client.return_value


@pytest.mark.parametrize("timeout_stage", ["open", "read"])
@pytest.mark.parametrize("with_backup", [False, True])
def test_maps_timeouts_defer_time_to_leave(
    state_root: Path, monkeypatch, capsys, timeout_stage, with_backup
):
    _seed_leave_by_flight()
    monkeypatch.setattr(precheck, "resolve_effective_home", lambda address, **kwargs: address)
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test")
    if with_backup:
        monkeypatch.setenv("TOMTOM_API_KEY", "test")
    else:
        monkeypatch.delenv("TOMTOM_API_KEY", raising=False)
    timeout = TimeoutError("maps timed out")
    response = MagicMock()
    response.__enter__.return_value.read.side_effect = timeout
    with (
        patch("precheck.ByAirClient.from_env") as byair,
        patch(
            "urllib.request.urlopen",
            side_effect=timeout if timeout_stage == "open" else None,
            return_value=response,
        ) as urlopen,
    ):
        byair.return_value.get_flight.return_value = _bna_flight()
        byair.return_value.get_airport.return_value = _BNA_AIRPORT
        events = precheck._run_cycle(now_utc=datetime(2026, 5, 18, 16, 0, tzinfo=UTC))

    assert urlopen.call_count == (2 if with_backup else 1)
    assert all(event["event"]["reason"] != "time_to_leave" for event in events)
    state = must(read_flight_state(12345))
    assert state["phase_markers"]["time_to_leave_fired"] is False
    error = capsys.readouterr().err
    assert "maps timed out" in error
    if with_backup:
        assert "ALL_PROVIDERS_FAILED" in error


def test_process_flight_fresh_gps_at_airport_stays_silent(state_root: Path, monkeypatch):
    """Fresh GPS at BNA + documented get_airport coords → no time_to_leave."""
    _seed_leave_by_flight()
    now = datetime(2026, 5, 18, 16, 45, 0, tzinfo=UTC)
    events, byair = _run_leave_by_cycle(
        now,
        gps=(_BNA_LAT, _BNA_LON, "2026-05-18T16:40:00Z"),
        monkeypatch=monkeypatch,
        state_root=state_root,
    )
    assert not any(e["event"]["reason"] == "time_to_leave" for e in events)
    byair.get_airport.assert_called_once_with(98)
    persisted = must(read_flight_state(12345))
    assert persisted["last_snapshot"]["dep_lat"] == _BNA_LAT
    assert persisted["last_snapshot"]["dep_lon"] == _BNA_LON


def test_process_flight_prior_coords_still_require_a_live_airport_lookup(
    state_root: Path, monkeypatch
):
    """Prior coordinates never replace live airport verification for suppression."""
    cached = {
        **_scheduled_snapshot(),
        "dep_lat": _BNA_LAT,
        "dep_lon": _BNA_LON,
    }
    _seed_leave_by_flight(last_snapshot=cached)
    now = datetime(2026, 5, 18, 16, 45, 0, tzinfo=UTC)
    events, byair = _run_leave_by_cycle(
        now,
        gps=(_BNA_LAT, _BNA_LON, "2026-05-18T16:40:00Z"),
        monkeypatch=monkeypatch,
        state_root=state_root,
    )
    assert not any(e["event"]["reason"] == "time_to_leave" for e in events)
    byair.get_airport.assert_called_once_with(98)


def test_process_flight_stale_or_absent_location_is_not_proof_away(state_root: Path, monkeypatch):
    """Stale or missing GPS after leave_by is not proof the owner is away."""
    _seed_leave_by_flight()
    now = datetime(2026, 5, 18, 16, 54, tzinfo=UTC)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: _ZeroTravelMaps())
    write_config({"home_address": "1 Example Street, Nashville, TN"})
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight()
        client.return_value.get_airport.return_value = _BNA_AIRPORT
        absent = precheck._run_cycle(now_utc=now)
    assert not any(e["event"]["reason"] == "time_to_leave" for e in absent)
    client.return_value.get_airport.assert_not_called()

    _seed_leave_by_flight()
    _write_current_location(
        state_root,
        latitude=_NASHVILLE_DOWNTOWN_LAT,
        longitude=_NASHVILLE_DOWNTOWN_LON,
        captured_at="2026-05-18T16:00:00Z",  # 54 min stale at 16:54
    )
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight()
        client.return_value.get_airport.return_value = _BNA_AIRPORT
        stale = precheck._run_cycle(now_utc=now)
    assert not any(e["event"]["reason"] == "time_to_leave" for e in stale)


def _leave_by_events(
    now: datetime,
    raw: dict,
    *,
    monkeypatch,
    state_root: Path,
    travel_seconds: int = 0,
    gps_captured_at: str | None = None,
    gps: tuple[float, float] = (_NASHVILLE_DOWNTOWN_LAT, _NASHVILLE_DOWNTOWN_LON),
) -> tuple[list[dict], MagicMock]:
    """One real `_run_cycle` over the seeded state; the `time_to_leave` events
    and the byAir client. Each caller owns its `state_root`, so no earlier
    delivery can mask this cycle's notice."""
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: _FixedTravelMaps(travel_seconds))
    if gps_captured_at is not None:
        _write_current_location(
            state_root, latitude=gps[0], longitude=gps[1], captured_at=gps_captured_at
        )
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = raw
        client.return_value.get_airport.return_value = _BNA_AIRPORT
        events = precheck._run_cycle(now_utc=now)
    # A silent result is only evidence when the flight was actually polled.
    client.return_value.get_flight.assert_called_once()
    leave_by = [e["event"] for e in events if e["event"]["reason"] == "time_to_leave"]
    return leave_by, client.return_value


def _status_flight(status: str, *, detail: str = "...", dep_time: str | None = None) -> dict:
    raw = _bna_flight(computed_status=status)
    raw["computed_status_detail"] = detail
    if dep_time is not None:
        raw["depTime"] = dep_time
    return raw


_AWAY_AT_1704 = "2026-05-18T17:00:00Z"


def test_process_flight_fresh_away_late_scheduled_fires_missed(state_root: Path, monkeypatch):
    """Fresh downtown GPS, 9 min after leave_by, documented `scheduled`: the
    one missed notice, after a single airport-coordinate lookup."""
    _seed_leave_by_flight()
    fired, byair = _leave_by_events(
        datetime(2026, 5, 18, 16, 54, tzinfo=UTC),
        _status_flight("scheduled"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        gps_captured_at="2026-05-18T16:50:00Z",
    )
    assert [e["missed"] for e in fired] == [True]
    byair.get_airport.assert_called_once_with(98)


@pytest.mark.parametrize("status", ["", "   ", "departed"])
def test_process_flight_fresh_away_late_non_predeparture_status_is_silent(
    state_root: Path, monkeypatch, status: str
):
    """P9a: empty, whitespace and gone statuses are not proof the flight has
    not left, so a late fire with clear-away GPS stays silent. Each case runs
    alone in a fresh state root."""
    _seed_leave_by_flight()
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 54, tzinfo=UTC),
        _status_flight(status),
        monkeypatch=monkeypatch,
        state_root=state_root,
        gps_captured_at="2026-05-18T16:50:00Z",
    )
    assert fired == []


def test_process_flight_reported_19_minute_seam_stays_silent(state_root: Path, monkeypatch):
    """P1: the reported incident. Real boarding polls 2 min apart were
    suppressed after leave_by 16:45 (travel 0); the 17:04 poll arrives with an
    empty status and no location. It is not the first poll after leave_by and
    carries neither away proof nor a documented status."""
    _seed_leave_by_flight(
        last_snapshot=_boarding_now_snapshot(), last_polled_at="2026-05-18T17:02:00Z"
    )
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 17, 4, tzinfo=UTC),
        _status_flight(""),
        monkeypatch=monkeypatch,
        state_root=state_root,
    )
    assert fired == []


def test_process_flight_reported_19_minute_seam_with_away_gps_stays_silent(
    state_root: Path, monkeypatch
):
    """N2c: the same empty-status poll with a fresh clear-away fix is still not
    proof the flight has not left."""
    _seed_leave_by_flight(
        last_snapshot=_boarding_now_snapshot(), last_polled_at="2026-05-18T17:02:00Z"
    )
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 17, 4, tzinfo=UTC),
        _status_flight(""),
        monkeypatch=monkeypatch,
        state_root=state_root,
        gps_captured_at=_AWAY_AT_1704,
    )
    assert fired == []


def test_process_flight_empty_status_29_minutes_late_stays_silent(state_root: Path, monkeypatch):
    """P1b: travel 30 min (leave_by 16:15), the 16:44 poll reports an empty
    status. The 10-minute scheduled cadence bound ended at 16:25."""
    _seed_leave_by_flight(last_polled_at="2026-05-18T16:34:00Z")
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 44, tzinfo=UTC),
        _status_flight(""),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=1800,
    )
    assert fired == []


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(_status_flight("check_in_open"), id="check-in-open"),
        pytest.param(
            _status_flight("boarding", detail="Boarding starts in 25 min"),
            id="premature-boarding",
        ),
    ],
)
def test_process_flight_first_poll_after_leave_by_fires_when_cadence_tightens(
    state_root: Path, monkeypatch, raw: dict
):
    """P2/P2b: the scheduled poll at 16:08 puts the next one at 16:18, the first
    after leave_by 16:15. The new snapshot's 2-minute cadence must not turn that
    poll into a missed one: the owner who has no location still gets the notice."""
    _seed_leave_by_flight(last_polled_at="2026-05-18T16:08:00Z")
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 18, tzinfo=UTC),
        raw,
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=1800,
    )
    assert [e["missed"] for e in fired] == [False]


def test_process_flight_first_poll_after_leave_by_timely_without_status_flip(
    state_root: Path, monkeypatch
):
    _seed_leave_by_flight(last_polled_at="2026-05-18T16:08:00Z")
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 18, tzinfo=UTC),
        _status_flight("scheduled"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=1800,
    )
    assert [e["missed"] for e in fired] == [False]


def test_process_flight_flip_out_of_real_boarding_without_gps_is_silent(
    state_root: Path, monkeypatch
):
    """P3/N1: a post-leave_by boarding poll at 16:40 already passed. The 16:42
    flip back to `scheduled` after a delay is not the first poll after leave_by
    16:40, and with no location there is no proof of being away."""
    _seed_leave_by_flight(
        last_snapshot=_boarding_now_snapshot(), last_polled_at="2026-05-18T16:40:00Z"
    )
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 42, tzinfo=UTC),
        _status_flight("scheduled", dep_time="2026-05-18T17:45:00+00:00"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=50 * 60,
    )
    assert fired == []


def test_process_flight_flip_out_of_real_boarding_with_away_gps_fires_missed(
    state_root: Path, monkeypatch
):
    """N1b: the same flip with a fresh clear-away fix is a missed notice, not
    timely copy for a late message."""
    _seed_leave_by_flight(
        last_snapshot=_boarding_now_snapshot(), last_polled_at="2026-05-18T16:40:00Z"
    )
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 42, tzinfo=UTC),
        _status_flight("scheduled", dep_time="2026-05-18T17:45:00+00:00"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=50 * 60,
        gps_captured_at="2026-05-18T16:38:00Z",
    )
    assert [e["missed"] for e in fired] == [True]


def test_process_flight_loosened_cadence_cannot_widen_the_first_poll_window(
    state_root: Path, monkeypatch
):
    """The prior `check_in_open` poll (2-min cadence) at 16:10 means 16:12 was the
    next poll; 16:18 after leave_by 16:15 is an outage gap. The new snapshot's
    10-minute `scheduled` cadence must not admit it as timely."""
    _seed_leave_by_flight(
        last_snapshot={**_scheduled_snapshot(), "computed_status": "check_in_open"},
        last_polled_at="2026-05-18T16:10:00Z",
    )
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 18, tzinfo=UTC),
        _status_flight("scheduled"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=1800,
    )
    assert fired == []


def test_process_flight_outage_gap_after_leave_by_needs_away_proof(state_root: Path, monkeypatch):
    """byAir was unreachable between the 16:00 poll and 16:50: the poll back is
    long past the cadence that scheduled it (leave_by 16:15)."""
    _seed_leave_by_flight(last_polled_at="2026-05-18T16:00:00Z")
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 50, tzinfo=UTC),
        _status_flight("scheduled"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=1800,
    )
    assert fired == []


def test_process_flight_unrecognised_prior_status_has_no_timely_window(
    state_root: Path, monkeypatch
):
    """A prior snapshot with an empty status cannot vouch for any cadence, so
    16:18 (leave_by 16:15) is missed and silent without location. The poll is
    due because an unpublished status falls to the ladder's 30-minute default."""
    _seed_leave_by_flight(
        last_snapshot={**_scheduled_snapshot(), "computed_status": ""},
        last_polled_at="2026-05-18T15:48:00Z",
    )
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 18, tzinfo=UTC),
        _status_flight("scheduled"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=1800,
    )
    assert fired == []


def test_process_flight_never_polled_flight_is_missed_after_leave_by(state_root: Path, monkeypatch):
    """sync_tripit seeds `last_polled_at` with no snapshot. The first real poll
    lands after leave_by: no earlier poll exists to measure a cadence from, so
    it is a missed notice and needs clear-away location."""
    markers = _phase_markers()
    markers["day_before_fired"] = True
    write_flight_state(
        _make_state(
            flight_id=12345,
            dep_airport_id=98,
            last_polled_at="2026-05-18T16:00:00Z",
            last_snapshot=None,
            phase_markers=markers,
        )
    )
    write_active_flights([12345])
    write_config({"home_address": "1 Example Street, Nashville, TN"})
    fired, _ = _leave_by_events(
        datetime(2026, 5, 18, 16, 20, tzinfo=UTC),
        _status_flight("scheduled"),
        monkeypatch=monkeypatch,
        state_root=state_root,
        travel_seconds=1800,
    )
    assert fired == []


# --- #349: the airport lookup is a third bounded call inside one flight ---

_BUDGET_NOW = datetime(2026, 5, 18, 16, 45, tzinfo=UTC)
_FRESH_AT_BNA = "2026-05-18T16:40:00Z"


def _kill_limit() -> float:
    return precheck._SCRIPT_KILL_BUDGET_SECONDS - precheck._INTERPRETER_TEARDOWN_HEADROOM_SECONDS


def _budget_cycle(
    state_root: Path,
    monkeypatch,
    *,
    first_flight_seconds: float,
    second_cached: bool,
    gps: bool = True,
    gps_captured_at: str = _FRESH_AT_BNA,
    now: datetime = _BUDGET_NOW,
    last_polled_at: str = "2026-05-18T15:00:00Z",
    second_time_to_leave_fired: bool = False,
    maps_configured: bool = True,
) -> tuple[list[dict], MagicMock, dict]:
    """Flight 1 polls slowly; flight 2 is due and may need the airport lookup.

    Every byAir call and the Maps query advance one injected clock, so the
    cycle's elapsed time is the simulated wall clock the 30 s kill compares to.
    Flight 1 already fired its `time_to_leave`, so it never asks for a lookup.
    """
    clock = {"t": 0.0}
    cached = {**_scheduled_snapshot(), "dep_lat": _BNA_LAT, "dep_lon": _BNA_LON}
    _seed_leave_by_flight(
        flight_id=1,
        last_snapshot=cached,
        last_polled_at=last_polled_at,
        time_to_leave_fired=True,
        active=[1, 2],
    )
    _seed_leave_by_flight(
        flight_id=2,
        last_snapshot=cached if second_cached else None,
        last_polled_at=last_polled_at,
        time_to_leave_fired=second_time_to_leave_fired,
        active=[1, 2],
    )
    if gps:
        _write_current_location(
            state_root, latitude=_BNA_LAT, longitude=_BNA_LON, captured_at=gps_captured_at
        )

    def get_flight(*, flight_id):
        clock["t"] += (
            first_flight_seconds if flight_id == 1 else precheck._BYAIR_CALL_TIMEOUT_SECONDS
        )
        return _bna_flight(flight_id=flight_id)

    def get_airport(airport_id):
        clock["t"] += precheck._BYAIR_CALL_TIMEOUT_SECONDS
        return _BNA_AIRPORT

    maps = _FixedTravelMaps(0, clock=clock, cost=8.0) if maps_configured else None
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.side_effect = get_flight
        client.return_value.get_airport.side_effect = get_airport
        events = precheck._run_cycle(now_utc=now, monotonic=lambda: clock["t"])
    return events, client.return_value, clock


@pytest.mark.parametrize("hours_earlier", [0, 6], ids=["in-window", "booked-outside-window"])
def test_flight_that_may_need_the_airport_lookup_defers_past_its_reserve(
    state_root: Path, monkeypatch, capsys, hours_earlier: int
):
    """P4: flight 1's slow poll ends at 9.9 s. Flight 2 is due with a fresh fix and
    no cached coordinates, so it may pay get_flight + get_airport + Maps (24 s)
    and would end at 33.9 s, past the 30 s kill. It defers to the next cycle
    instead; its state is untouched and no alert is derived from the skipped
    presence check."""
    offset = timedelta(hours=hours_earlier)
    prior_poll = datetime(2026, 5, 18, 15, tzinfo=UTC) - offset
    events, byair, clock = _budget_cycle(
        state_root,
        monkeypatch,
        first_flight_seconds=9.9,
        second_cached=False,
        now=_BUDGET_NOW - offset,
        gps_captured_at=(datetime.fromisoformat(_FRESH_AT_BNA) - offset).isoformat(),
        last_polled_at=prior_poll.isoformat(),
    )
    assert byair.get_flight.call_count == 1
    byair.get_airport.assert_not_called()
    assert clock["t"] <= _kill_limit()
    assert [e for e in events if e["event"]["reason"] == "time_to_leave"] == []
    assert must(read_flight_state(2))["last_polled_at"] == prior_poll.isoformat()
    assert "deferring 1 to next cycle" in capsys.readouterr().err


def test_prior_airport_coordinates_keep_the_live_lookup_budget_reserve(
    state_root: Path, monkeypatch
):
    _, byair, clock = _budget_cycle(
        state_root, monkeypatch, first_flight_seconds=9.9, second_cached=True
    )
    assert byair.get_flight.call_count == 1
    byair.get_airport.assert_not_called()
    assert clock["t"] == pytest.approx(9.9)
    assert clock["t"] <= _kill_limit()


def test_flight_with_budget_left_looks_up_the_airport_and_stays_silent_there(
    state_root: Path, monkeypatch
):
    """Flight 1 ends at 1 s, inside the lookup flight's reduced start deadline.
    Flight 2 checks the fresh fix at BNA and skips Maps and the alert."""
    events, byair, clock = _budget_cycle(
        state_root, monkeypatch, first_flight_seconds=1.0, second_cached=False
    )
    assert byair.get_flight.call_count == 2
    byair.get_airport.assert_called_once_with(98)
    assert clock["t"] == pytest.approx(13.0)
    assert clock["t"] <= _kill_limit()
    assert [e for e in events if e["event"]["reason"] == "time_to_leave"] == []


@pytest.mark.parametrize(
    "case",
    [
        pytest.param({"second_time_to_leave_fired": True}, id="marker-already-fired"),
        pytest.param({"maps_configured": False}, id="maps-not-configured"),
        pytest.param({"gps": False}, id="no-fresh-fix"),
    ],
)
def test_airport_lookup_is_not_made_when_no_time_to_leave_can_fire(
    state_root: Path, monkeypatch, case: dict
):
    """Outside the marker / fresh-fix / Maps gates the alert is silent
    whatever presence says, so the lookup is neither made nor reserved for:
    flight 2 starts at 9.9 s and polls."""
    _, byair, _ = _budget_cycle(
        state_root, monkeypatch, first_flight_seconds=9.9, second_cached=False, **case
    )
    assert byair.get_flight.call_count == 2
    byair.get_airport.assert_not_called()


def test_flight_needing_both_the_reader_and_the_lookup_is_not_starved(
    state_root: Path, monkeypatch
):
    """An available operator zone is used even when presence needs a lookup."""
    markers = _phase_markers()  # day_before not fired yet: the reader may spawn
    write_flight_state(
        _make_state(
            flight_id=12345,
            dep_airport_id=98,
            last_polled_at="2026-05-18T15:00:00Z",
            last_snapshot=_scheduled_snapshot(),
            phase_markers=markers,
        )
    )
    write_active_flights([12345])
    write_config({"home_address": "1 Example Street, Nashville, TN"})
    _write_current_location(
        state_root,
        latitude=_NASHVILLE_DOWNTOWN_LAT,
        longitude=_NASHVILLE_DOWNTOWN_LON,
        captured_at=_FRESH_AT_BNA,
    )
    clock = {"t": 0.0}
    monkeypatch.setattr(
        precheck, "_maybe_maps_client", lambda: _FixedTravelMaps(0, clock=clock, cost=8.0)
    )
    reader = _CountingReader(_CHICAGO)

    def bounded_reader():
        clock["t"] += precheck._READER_RESERVE_SECONDS
        return reader()

    def get_flight(*, flight_id):
        clock["t"] += precheck._BYAIR_CALL_TIMEOUT_SECONDS
        return _bna_flight()

    def get_airport(airport_id):
        clock["t"] += precheck._BYAIR_CALL_TIMEOUT_SECONDS
        return _BNA_AIRPORT

    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.side_effect = get_flight
        client.return_value.get_airport.side_effect = get_airport
        events = precheck._run_cycle(
            now_utc=_BUDGET_NOW, monotonic=lambda: clock["t"], operator_tz_reader=bounded_reader
        )
    assert reader.calls == 1
    client.return_value.get_airport.assert_called_once_with(98)
    day_before = _day_before_events(events)
    assert [(e["day_label"], e["day_label_tz"]) for e in day_before] == [
        ("today", "America/Chicago")
    ]
    assert [e["event"]["missed"] for e in events if e["event"]["reason"] == "time_to_leave"] == [
        False
    ]
    assert must(read_flight_state(12345))["last_polled_at"] != "2026-05-18T15:00:00Z"

    assert clock["t"] == pytest.approx(25.0)
    assert clock["t"] <= _kill_limit()


def test_process_flight_get_flight_shape_without_nested_coords_does_not_invent(
    state_root: Path, monkeypatch
):
    """The repository get_flight.depAirport shape (id/name/code only) is not
    a coordinate source; presence waits for get_airport."""
    _seed_leave_by_flight()
    now = datetime(2026, 5, 18, 16, 45, 0, tzinfo=UTC)
    events, byair = _run_leave_by_cycle(
        now,
        gps=(_BNA_LAT, _BNA_LON, "2026-05-18T16:40:00Z"),
        airport={"id": 98, "code": "BNA", "name": "Nashville International Airport"},
        monkeypatch=monkeypatch,
        state_root=state_root,
    )
    byair.get_airport.assert_called_once_with(98)
    persisted = must(read_flight_state(12345))
    assert persisted["last_snapshot"].get("dep_lat") is None
    ttl = [e["event"] for e in events if e["event"]["reason"] == "time_to_leave"]
    assert len(ttl) == 1
    assert ttl[0]["missed"] is False


def test_budget_deferred_flight_runs_before_its_refreshed_predecessor_next_tick(
    state_root: Path, monkeypatch
):
    # The first flight consumes the lookup window on every two-minute tick.
    # Its successful refresh must give the still-old second flight priority.
    _budget_cycle(state_root, monkeypatch, first_flight_seconds=9.9, second_cached=False)
    before = must(read_flight_state(2))["last_polled_at"]
    now = _BUDGET_NOW + timedelta(minutes=2)
    clock = {"t": 0.0}
    calls: list[int] = []

    def get_flight(*, flight_id):
        calls.append(flight_id)
        clock["t"] += 6.0
        return _bna_flight(flight_id=flight_id)

    def get_airport(airport_id):
        clock["t"] += 6.0
        return _BNA_AIRPORT

    monkeypatch.setattr(
        precheck, "_maybe_maps_client", lambda: _FixedTravelMaps(0, clock=clock, cost=8.0)
    )
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.side_effect = get_flight
        client.return_value.get_airport.side_effect = get_airport
        events = precheck._run_cycle(now_utc=now, monotonic=lambda: clock["t"])
    assert calls[0] == 2
    assert must(read_flight_state(2))["last_polled_at"] != before
    assert clock["t"] <= _kill_limit()
    assert [e for e in events if e["event"]["reason"] == "time_to_leave"] == []


def test_live_departure_airport_identity_replaces_the_prior_airport_for_presence(
    state_root: Path, monkeypatch
):
    cached = {**_scheduled_snapshot(), "dep_lat": _BNA_LAT, "dep_lon": _BNA_LON}
    _seed_leave_by_flight(last_snapshot=cached)
    raw = _bna_flight()
    raw["depAirport"]["id"] = 777
    now = datetime(2026, 5, 18, 16, 54, tzinfo=UTC)
    _write_current_location(
        state_root, latitude=_BNA_LAT, longitude=_BNA_LON, captured_at="2026-05-18T16:50:00Z"
    )
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: _FixedTravelMaps(0))
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = raw
        client.return_value.get_airport.return_value = {"lat": 40.0, "lon": -105.0}
        events = precheck._run_cycle(now_utc=now)
    client.return_value.get_airport.assert_called_once_with(777)
    assert [e["event"]["missed"] for e in events if e["event"]["reason"] == "time_to_leave"] == [
        True
    ]
    assert must(read_flight_state(12345))["last_snapshot"]["dep_lat"] == 40.0


def test_failed_live_airport_lookup_does_not_turn_prior_coords_into_away_proof(
    state_root: Path, monkeypatch
):
    cached = {**_scheduled_snapshot(), "dep_lat": 40.0, "dep_lon": -105.0}
    _seed_leave_by_flight(last_snapshot=cached)
    now = datetime(2026, 5, 18, 16, 54, tzinfo=UTC)
    _write_current_location(
        state_root, latitude=_BNA_LAT, longitude=_BNA_LON, captured_at="2026-05-18T16:50:00Z"
    )
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: _FixedTravelMaps(0))
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight()
        client.return_value.get_airport.side_effect = urllib.error.URLError("fixture unavailable")
        events = precheck._run_cycle(now_utc=now)
    client.return_value.get_airport.assert_called_once_with(98)
    assert not any(e["event"]["reason"] == "time_to_leave" for e in events)


def test_precheck_real_maps_fallback_fits_the_reserved_aggregate_budget(monkeypatch, tmp_path):
    monkeypatch.setenv("FLIGHT_ASSIST_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "synthetic-key")
    monkeypatch.setenv("TOMTOM_API_KEY", "synthetic-key")
    elapsed = {"t": 0.0}
    requests: list[float] = []

    def get_json(url, timeout):
        requests.append(timeout)
        elapsed["t"] += timeout
        if len(requests) == 1:
            return {"status": "REQUEST_DENIED", "error_message": "synthetic Google failure"}
        if len(requests) in {2, 3}:
            return {"results": [{"position": {"lat": 36.0, "lon": -86.0}}]}
        return {"routes": [{"summary": {"travelTimeInSeconds": 60, "lengthInMeters": 1000}}]}

    with patch("maps_client._get_json", side_effect=get_json):
        maps = precheck._maybe_maps_client()
        assert maps is not None
        result = maps.travel_time("Origin Street", "Destination Airport")
    assert result.source == "tomtom"
    assert result.duration_seconds == 60
    assert len(requests) == 4
    assert elapsed["t"] <= precheck._MAPS_CALL_TIMEOUT_SECONDS


@pytest.mark.parametrize("initial", [None, "away", "airport"])
def test_one_location_snapshot_drives_presence_and_routing_when_host_replaces_it(
    state_root: Path, monkeypatch, initial
):
    _seed_leave_by_flight()
    now = datetime(2026, 5, 18, 16, 54, tzinfo=UTC)
    old = (
        (_NASHVILLE_DOWNTOWN_LAT, _NASHVILLE_DOWNTOWN_LON)
        if initial == "away"
        else (_BNA_LAT, _BNA_LON)
    )
    if initial is not None:
        _write_current_location(
            state_root, latitude=old[0], longitude=old[1], captured_at="2026-05-18T16:50:00Z"
        )
    maps = _FixedTravelMaps(0)
    origins: list[str] = []
    original_query = maps.travel_time

    def query(*, origin, destination):
        origins.append(origin)
        return original_query(origin=origin, destination=destination)

    monkeypatch.setattr(maps, "travel_time", query)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)

    def get_flight(*, flight_id):
        replacement = (
            (_BNA_LAT, _BNA_LON)
            if initial != "airport"
            else (_NASHVILLE_DOWNTOWN_LAT, _NASHVILLE_DOWNTOWN_LON)
        )
        _write_current_location(
            state_root,
            latitude=replacement[0],
            longitude=replacement[1],
            captured_at="2026-05-18T16:50:00Z",
        )
        return _bna_flight()

    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.side_effect = get_flight
        client.return_value.get_airport.return_value = _BNA_AIRPORT
        events = precheck._run_cycle(now_utc=now)
    expected = f"{old[0]},{old[1]}" if initial is not None else "1 Example Street, Nashville, TN"
    assert origins == ([] if initial == "airport" else [expected])
    assert client.return_value.get_airport.call_count == (0 if initial is None else 1)
    leave_notices = [item for item in events if item["event"]["reason"] == "time_to_leave"]
    assert bool(leave_notices) == (initial == "away")


def test_failed_maps_poll_does_not_make_a_later_missed_notice_timely_without_away_proof(
    state_root: Path, monkeypatch
):
    _seed_leave_by_flight()
    first = datetime(2026, 5, 18, 16, 46, tzinfo=UTC)
    maps = _FixedTravelMaps(0)
    original = maps.travel_time
    failed = True

    def query(*, origin, destination):
        nonlocal failed
        if failed:
            failed = False
            raise precheck.MapsError("UNAVAILABLE", "synthetic transient map failure")
        return original(origin=origin, destination=destination)

    monkeypatch.setattr(maps, "travel_time", query)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight()
        before = precheck._run_cycle(now_utc=first)
        after = precheck._run_cycle(now_utc=first + timedelta(minutes=10))
    assert client.return_value.get_flight.call_count == 2
    assert not any(item["event"]["reason"] == "time_to_leave" for item in before + after)


def test_early_traffic_checks_are_spaced_and_leave_notice_uses_fresh_traffic(
    state_root: Path, monkeypatch
):
    _seed_leave_by_flight(last_polled_at="2026-05-18T10:30:00Z")
    first = datetime(2026, 5, 18, 14, 55, tzinfo=UTC)
    early = _FixedTravelMaps(30 * 60).travel_time(origin="", destination="")
    heavier = _FixedTravelMaps(59 * 60).travel_time(origin="", destination="")
    maps = MagicMock()
    maps.travel_time.side_effect = [early, early, heavier, heavier]
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    sent = []
    with patch("precheck.ByAirClient.from_env") as client:
        byair = client.return_value
        byair.get_flight.return_value = _bna_flight(computed_status="check_in_open")
        for minutes in range(0, 53, 2):
            now = first + timedelta(minutes=minutes)
            events = precheck._run_cycle(now_utc=now)
            notices = [item for item in events if item["event"]["reason"] == "time_to_leave"]
            if minutes == 0:
                maps.travel_time.assert_called_once()
                gate = must(read_flight_state(12345))["traffic_recheck"]
                assert set(gate) == {"signature", "not_before"}
            if minutes == 52:
                assert len(notices) == 1
                assert notices[0]["event"]["missed"] is False
                assert notices[0]["event"]["leave_by"] == "2026-05-18T15:46:00+00:00"
                assert notices[0]["event"]["travel_time_minutes"] == 59
                assert precheck._deliver(
                    notices, now_utc=now, time_left=lambda: 75, send=sent.append
                ) == {"sent": 1, "send_failed": []}
            else:
                assert notices == []
        assert byair.get_flight.call_count == 27
        assert maps.travel_time.call_count == 4
        assert "59 min drive with current traffic" in sent[0]
        assert precheck._run_cycle(now_utc=first + timedelta(minutes=54)) == []
        assert maps.travel_time.call_count == 4


@pytest.mark.parametrize(
    ("dep_time", "minute"),
    [
        ("2026-05-18T17:00:00+00:00", 0),
        ("2026-05-18T17:20:00+00:00", 20),
        (None, 0),
        ("invalid", 0),
    ],
)
@pytest.mark.parametrize("away", [False, True], ids=["no-gps", "fresh-away"])
def test_maps_stops_at_effective_departure_even_if_check_in_stays_open(
    state_root: Path, monkeypatch, dep_time, minute, away
):
    departure = datetime(2026, 5, 18, 17, minute, tzinfo=UTC)
    _seed_leave_by_flight(
        last_snapshot={**_scheduled_snapshot(), "computed_status": "check_in_open"},
        last_polled_at=(departure - timedelta(minutes=2)).isoformat(),
    )
    maps = MagicMock(wraps=_FixedTravelMaps(30 * 60))
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    with patch("precheck.ByAirClient.from_env") as client:
        byair = client.return_value
        byair.get_flight.return_value = _bna_flight(
            computed_status="check_in_open", dep_time=dep_time
        )
        byair.get_airport.return_value = _BNA_AIRPORT
        for minutes in range(0, 20, 2):
            now = departure + timedelta(minutes=minutes)
            if away:
                _write_current_location(
                    state_root,
                    latitude=_NASHVILLE_DOWNTOWN_LAT,
                    longitude=_NASHVILLE_DOWNTOWN_LON,
                    captured_at=now.isoformat(),
                )
            events = precheck._run_cycle(now_utc=now)
            assert not any(item["event"]["reason"] == "time_to_leave" for item in events)
        assert byair.get_flight.call_count == 10
        byair.get_airport.assert_not_called()
    maps.travel_time.assert_not_called()


@pytest.mark.parametrize("at_airport", [False, True], ids=["no-gps", "at-airport"])
def test_earlier_effective_departure_opens_maps_window_before_booked_departure(
    state_root: Path, monkeypatch, at_airport
):
    _seed_leave_by_flight(last_polled_at="2026-05-18T09:45:00Z")
    live_departure = datetime(2026, 5, 18, 16, 30, tzinfo=UTC)
    # 5h45 until the live departure, but 6h15 until the 17:00 booking.
    now = datetime(2026, 5, 18, 10, 45, tzinfo=UTC)
    before_window = now - timedelta(minutes=20)
    if at_airport:
        _write_current_location(
            state_root, latitude=_BNA_LAT, longitude=_BNA_LON, captured_at=before_window.isoformat()
        )
    maps = MagicMock(wraps=_FixedTravelMaps(30 * 60))
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    with patch("precheck.ByAirClient.from_env") as client:
        byair = client.return_value
        byair.get_flight.return_value = _bna_flight(
            computed_status="check_in_open", dep_time=live_departure.isoformat()
        )
        byair.get_airport.return_value = _BNA_AIRPORT
        precheck._run_cycle(now_utc=before_window)
        byair.get_flight.assert_called_once_with(flight_id=12345)
        byair.get_airport.assert_not_called()
        maps.travel_time.assert_not_called()

        precheck._run_cycle(now_utc=now)
        assert byair.get_flight.call_count == 2
        if at_airport:
            byair.get_airport.assert_called_once_with(98)
            maps.travel_time.assert_not_called()
        else:
            byair.get_airport.assert_not_called()
            maps.travel_time.assert_called_once_with(
                origin="1 Example Street, Nashville, TN",
                destination="Nashville International Airport",
            )


@pytest.mark.parametrize("poll_fails", [False, True], ids=["on-cadence", "late-recovery"])
def test_earlier_effective_departure_tightens_scheduled_poll_cadence(
    state_root: Path, monkeypatch, poll_fails
):
    first = datetime(2026, 5, 18, 8, 0, tzinfo=UTC)
    live_departure = first + timedelta(hours=1)
    leave_by = first + timedelta(minutes=15)
    _seed_leave_by_flight(last_polled_at=(first - timedelta(minutes=30)).isoformat())
    maps = MagicMock(wraps=_FixedTravelMaps(30 * 60))
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)

    def poll(now, **kwargs):
        return [item["event"] for item in precheck._run_cycle(now_utc=now, **kwargs)]

    with patch("precheck.ByAirClient.from_env") as client:
        get_flight = client.return_value.get_flight
        get_flight.return_value = _bna_flight(dep_time=live_departure.isoformat())
        events = precheck._run_cycle(now_utc=first)
        assert [item["event"]["reason"] for item in events] == ["delay"]
        # Confirm the departure change so the delivery retry cannot force an early poll.
        assert precheck._deliver(events, now_utc=first, time_left=lambda: 75, send=MagicMock()) == {
            "sent": 1,
            "send_failed": [],
        }
        maps.travel_time.assert_called_once()
        first_observation = must(read_flight_state(12345))
        assert poll(first + timedelta(minutes=8)) == []
        assert get_flight.call_count == 1

        if poll_fails:
            get_flight.side_effect = urllib.error.URLError("synthetic byAir failure")
        failures: set[int] = set()
        assert poll(first + timedelta(minutes=10), poll_failures=failures) == []
        assert get_flight.call_count == 2  # polls before leave-by despite the 17:00 booking

        if poll_fails:
            assert failures == {12345}
            assert read_flight_state(12345) == first_observation
            get_flight.side_effect = None
            # Recovery is due, but outside 10 minutes plus one scheduler tick.
            # Without away GPS, it must not be treated as a timely notice.
            assert poll(leave_by + timedelta(minutes=1)) == []
        else:
            assert maps.travel_time.call_count == 2
            (notice,) = poll(first + timedelta(minutes=20))
            assert notice["reason"] == "time_to_leave"
            assert notice["leave_by"] == leave_by.isoformat()
            assert notice["missed"] is False
        assert get_flight.call_count == 3


@pytest.mark.parametrize("unsafe_quota_store", [False, True])
def test_actual_delay_moves_leave_warning_and_pending_retry_does_not_query_maps(
    state_root: Path, monkeypatch, unsafe_quota_store
):
    _seed_leave_by_flight(
        last_snapshot={**_scheduled_snapshot(), "computed_status": "check_in_open"},
        last_polled_at="2026-05-18T16:58:00Z",
    )
    booked_departure = datetime(2026, 5, 18, 17, 0, tzinfo=UTC)
    live_departure = booked_departure + timedelta(hours=1)
    leave_by = live_departure - timedelta(minutes=45)
    maps = MagicMock(wraps=_FixedTravelMaps(30 * 60))
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)

    def poll(now):
        return [
            item
            for item in precheck._run_cycle(now_utc=now)
            if item["event"]["reason"] == "time_to_leave"
        ]

    with patch("precheck.ByAirClient.from_env") as client:
        byair = client.return_value
        byair.get_flight.return_value = _bna_flight(computed_status="check_in_open")
        assert poll(booked_departure) == []
        maps.travel_time.assert_not_called()
        byair.get_flight.return_value["depTime"] = live_departure.isoformat()
        assert poll(leave_by - timedelta(minutes=2)) == []
        first = poll(leave_by)
        assert len(first) == 1
        assert first[0]["event"]["leave_by"] == leave_by.isoformat()
        assert first[0]["event"]["missed"] is False
        assert maps.travel_time.call_count == 2

        send = MagicMock()
        assert precheck._deliver(first, now_utc=leave_by, time_left=lambda: 0, send=send) == {
            "sent": 0,
            "send_failed": [first[0]["notification_id"]],
        }
        send.assert_not_called()
        quota_file = state_root / "maps-quota.json"
        quota_data = b'{"schema_version":1,"flights":{}}'
        if unsafe_quota_store:
            quota_file.write_bytes(quota_data)
            quota_file.chmod(0o666)
        assert poll(leave_by + timedelta(minutes=2)) == []
        assert poll(leave_by + timedelta(minutes=4)) == []
        retry_at = leave_by + timedelta(minutes=5)
        retry = poll(retry_at)
        assert retry == first
        assert maps.travel_time.call_count == 2
        assert precheck._deliver(retry, now_utc=retry_at, time_left=lambda: 75, send=send) == {
            "sent": 1,
            "send_failed": [],
        }
        send.assert_called_once()
        assert poll(leave_by + timedelta(minutes=7)) == []
        assert maps.travel_time.call_count == 2
        assert byair.get_flight.call_count == 7
        if unsafe_quota_store:
            assert quota_file.read_bytes() == quota_data
            assert quota_file.stat().st_mode & 0o777 == 0o666


@pytest.mark.parametrize("changed", ["gps", "destination", "scheduled", "live_departure"])
def test_early_traffic_gate_requeries_on_changed_inputs(state_root: Path, monkeypatch, changed):
    _seed_leave_by_flight(last_polled_at="2026-05-18T12:30:00Z")
    first = datetime(2026, 5, 18, 13, 0, tzinfo=UTC)
    maps = MagicMock(wraps=_FixedTravelMaps(30 * 60))
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    raw = _bna_flight(computed_status="check_in_open")

    def gps(now, lat):
        _write_current_location(
            state_root, latitude=lat, longitude=_NASHVILLE_DOWNTOWN_LON, captured_at=now.isoformat()
        )

    with patch("precheck.ByAirClient.from_env") as client:
        byair = client.return_value
        byair.get_flight.return_value = raw
        byair.get_airport.return_value = _BNA_AIRPORT
        gps(first, _NASHVILLE_DOWNTOWN_LAT)
        precheck._run_cycle(now_utc=first)
        gps(first + timedelta(minutes=2), _NASHVILLE_DOWNTOWN_LAT)
        precheck._run_cycle(now_utc=first + timedelta(minutes=2))
        maps.travel_time.assert_called_once()  # a newer timestamp alone is not a route change
        if changed == "gps":
            gps(first + timedelta(minutes=4), _NASHVILLE_DOWNTOWN_LAT + 0.01)
        elif changed == "destination":
            raw["depAirport"]["name"] = "Different Airport"
        elif changed == "scheduled":
            state = must(read_flight_state(12345))
            state["scheduled_dep_time"] = "2026-05-18T17:20:00+00:00"
            write_flight_state(state)
        else:
            raw["depTime"] = "2026-05-18T17:20:00+00:00"
        precheck._run_cycle(now_utc=first + timedelta(minutes=4))
        assert maps.travel_time.call_count == 2
        assert byair.get_flight.call_count == 3


def test_failed_early_refresh_retries_on_the_next_flight_poll(state_root: Path, monkeypatch):
    _seed_leave_by_flight(last_polled_at="2026-05-18T12:30:00Z")
    first = datetime(2026, 5, 18, 13, 0, tzinfo=UTC)
    estimate = _FixedTravelMaps(30 * 60).travel_time(origin="", destination="")
    maps = MagicMock()
    maps.travel_time.side_effect = [
        estimate,
        precheck.MapsError("UNAVAILABLE", "synthetic transient map failure"),
        estimate,
    ]
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight(computed_status="check_in_open")
        precheck._run_cycle(now_utc=first)
        precheck._run_cycle(now_utc=first + timedelta(minutes=2))
        maps.travel_time.assert_called_once()
        precheck._run_cycle(now_utc=first + timedelta(minutes=30))
        assert "traffic_recheck" not in must(read_flight_state(12345))
        precheck._run_cycle(now_utc=first + timedelta(minutes=32))
        assert maps.travel_time.call_count == 3
        assert "traffic_recheck" in must(read_flight_state(12345))


@pytest.mark.parametrize(
    ("raw", "mode", "diagnostic"),
    [
        (
            '{"schema_version":3,"flights":{}}',
            0o600,
            "Restore a readable schema-1 or schema-2 quota file",
        ),
        ('{"schema_version":1,"flights":{}}', 0o666, "Expected quota file mode 0600"),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "flights": {
                        "12345": {
                            "signature": "a" * 64,
                            "deadlines": {"google": "2026-05-18T16:24:00Z"},
                        }
                    },
                }
            ),
            0o600,
            "Invalid quota store flight record",
        ),
    ],
)
def test_bad_quota_store_blocks_maps_but_keeps_flight_polling(
    state_root, monkeypatch, capsys, raw, mode, diagnostic
):
    _seed_leave_by_flight(last_polled_at="2026-05-18T15:40:00Z")
    quota_file = state_root / "maps-quota.json"
    quota_file.write_text(raw)
    quota_file.chmod(mode)
    maps_factory = MagicMock(return_value=None)
    monkeypatch.setattr(precheck, "_maybe_maps_client", maps_factory)
    now = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight(computed_status="check_in_open")
        precheck._run_cycle(now_utc=now)
        client.return_value.get_flight.assert_called_once_with(flight_id=12345)
    maps_factory.assert_not_called()
    state = must(read_flight_state(12345))
    assert datetime.fromisoformat(state["last_polled_at"]) == now
    assert state["schema_version"] == 9
    assert quota_file.read_text() == raw
    warning = capsys.readouterr().err
    assert "Maps unavailable" in warning
    assert diagnostic in warning


def test_offset_departure_caps_utc_quota_deadline_and_preserves_fallback_notice(
    state_root, monkeypatch
):
    _seed_leave_by_flight(last_polled_at="2026-05-18T15:40:00Z")
    monkeypatch.setattr(precheck, "resolve_effective_home", lambda address, **kwargs: address)
    now = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
    backup = TomTomClient("fixture")
    maps = MapsClient("fixture", tomtom=backup)
    google = MagicMock(side_effect=precheck.MapsError("OVER_QUERY_LIMIT", "fixture quota"))
    tomtom = MagicMock(return_value=TravelTime(600, 600, 1.0, 10000, "origin", "airport", "tomtom"))
    monkeypatch.setattr(maps, "_google_travel_time", google)
    monkeypatch.setattr(backup, "travel_time", tomtom)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)

    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight(
            computed_status="check_in_open", dep_time="2026-05-18T10:19:00-06:00"
        )
        events = precheck._run_cycle(now_utc=now)

    google.assert_called_once()
    tomtom.assert_called_once()
    (notice,) = [item["event"] for item in events if item["event"]["reason"] == "time_to_leave"]
    assert datetime.fromisoformat(notice["leave_by"]) == now
    assert notice["missed"] is False
    data = json.loads((state_root / "maps-quota.json").read_bytes())
    assert data["flights"]["12345"]["deadlines"] == {"google": "2026-05-18T16:04:00+00:00"}


def test_google_quota_survives_tomtom_success_and_next_cycle(state_root, monkeypatch):
    _seed_leave_by_flight(last_polled_at="2026-05-18T15:40:00Z")
    first = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
    calls: list[str] = []
    raw = _bna_flight(computed_status="check_in_open")
    coordinates: tuple[float, float] | None = (36.2, -87.0)
    monkeypatch.setattr(precheck, "fresh_live_coordinates", lambda _: coordinates)
    monkeypatch.setattr(precheck, "resolve_effective_home", lambda address, **kwargs: address)

    def google(*_):
        calls.append("google")
        raise precheck.MapsError("OVER_QUERY_LIMIT", "fixture quota")

    def tomtom(*_):
        # The same lock excludes another cycle throughout dispatch and persistence.
        with pytest.raises(DeliveryBusy), notification_store(now_utc=first):
            pytest.fail("Precheck did not hold notifications.lock")
        calls.append("tomtom")
        return TravelTime(1800, 1800, 1.0, 10000, "origin", "airport", "tomtom")

    def make_maps():
        backup = TomTomClient("fixture")
        monkeypatch.setattr(backup, "travel_time", tomtom)
        client = MapsClient("fixture", tomtom=backup)
        monkeypatch.setattr(client, "_google_travel_time", google)
        return client

    monkeypatch.setattr(precheck, "_maybe_maps_client", make_maps)
    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = raw
        precheck._run_cycle(now_utc=first)
        quota_file = state_root / "maps-quota.json"
        data = json.loads(quota_file.read_bytes())
        assert data["flights"]["12345"]["schema_version"] == 2
        assert data["flights"]["12345"]["deadlines"] == {
            "google": (first + timedelta(minutes=30)).isoformat()
        }
        assert "traffic_recheck" not in must(read_flight_state(12345))
        coordinates = (36.2001, -87.0001)
        raw["depTime"] = "2026-05-18T16:50:00Z"
        precheck._run_cycle(now_utc=first + timedelta(minutes=2))
        assert calls == ["google", "tomtom", "tomtom"]
        assert json.loads(quota_file.read_bytes()) == data
        coordinates = None
        precheck._run_cycle(now_utc=first + timedelta(minutes=4))
        assert calls == ["google"] + ["tomtom"] * 3
        assert json.loads(quota_file.read_bytes()) == data
        coordinates = (36.201, -87.001)
        precheck._run_cycle(now_utc=first + timedelta(minutes=6))
        assert calls == ["google"] + ["tomtom"] * 4
        assert json.loads(quota_file.read_bytes()) == data
        raw["depAirport"]["name"] = "Changed airport"
        precheck._run_cycle(now_utc=first + timedelta(minutes=8))
        assert calls == ["google"] + ["tomtom"] * 4 + ["google", "tomtom"]
        updated = json.loads(quota_file.read_bytes())
        assert updated["flights"]["12345"]["signature"] != data["flights"]["12345"]["signature"]


@pytest.mark.parametrize(
    ("minutes_since_refusal", "minutes_until_leave_by"),
    [(-1, 60), (2, 5), (2, 0)],
    ids=["clock-rollback", "earlier-leave-by", "leave-by-now"],
)
def test_recorded_quota_deadline_survives_clock_and_leave_by_changes(
    state_root, monkeypatch, minutes_since_refusal, minutes_until_leave_by
):
    state_root.mkdir(parents=True)
    first = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
    expiry = first + timedelta(minutes=30)
    backup = TomTomClient("fixture")
    maps = MapsClient("fixture", tomtom=backup)
    google = MagicMock(side_effect=precheck.MapsError("OVER_QUERY_LIMIT", "fixture quota"))
    tomtom = MagicMock(return_value=TravelTime(600, 600, 1.0, 10000, "origin", "airport", "tomtom"))
    monkeypatch.setattr(maps, "_google_travel_time", google)
    monkeypatch.setattr(backup, "travel_time", tomtom)

    def query(now, latest_leave_by):
        return precheck._query_maps_with_quota(
            maps,
            precheck.MapsQuotaStore.load(),
            12345,
            "a" * 64,
            "home",
            "airport",
            now,
            latest_leave_by,
        )

    query(first, first + timedelta(hours=1))
    path = state_root / "maps-quota.json"
    recorded = path.read_bytes()
    assert json.loads(recorded)["flights"]["12345"]["deadlines"] == {"google": expiry.isoformat()}

    now = first + timedelta(minutes=minutes_since_refusal)
    assert query(now, now + timedelta(minutes=minutes_until_leave_by)) is tomtom.return_value
    google.assert_called_once()
    assert tomtom.call_count == 2
    assert path.read_bytes() == recorded

    google.side_effect = None
    google.return_value = TravelTime(600, 600, 1.0, 10000, "origin", "airport", "google")
    assert query(expiry, first + timedelta(hours=1)) is google.return_value
    assert google.call_count == 2
    assert json.loads(path.read_bytes())["flights"] == {}


def test_failed_single_hold_recovery_probe_is_not_repeated(state_root, monkeypatch):
    _seed_leave_by_flight(last_polled_at="2026-05-18T15:40:00Z")
    first = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
    backup = TomTomClient("fixture")
    maps = MapsClient("fixture", tomtom=backup)
    calls = MagicMock()
    timeout = urllib.error.URLError(TimeoutError())
    calls.google.side_effect = [
        precheck.MapsError("OVER_QUERY_LIMIT", "fixture quota"),
        timeout,
        timeout,
        timeout,
    ]
    calls.tomtom.side_effect = [
        TravelTime(1800, 1800, 1.0, 10000, "origin", "airport", "tomtom"),
        timeout,
        timeout,
        timeout,
    ]
    monkeypatch.setattr(maps, "_google_travel_time", calls.google)
    monkeypatch.setattr(backup, "travel_time", calls.tomtom)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    monkeypatch.setattr(precheck, "resolve_effective_home", lambda address, **kwargs: address)
    path = state_root / "maps-quota.json"

    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight(computed_status="check_in_open")
        precheck._run_cycle(now_utc=first)
        precheck._run_cycle(now_utc=first + timedelta(minutes=2))
        assert [entry[0] for entry in calls.mock_calls] == ["google", "tomtom", "tomtom", "google"]
        recorded = path.read_bytes()
        row = json.loads(recorded)["flights"]["12345"]
        assert row["deadlines"] == {"google": (first + timedelta(minutes=30)).isoformat()}
        assert row["hint"] == {"kind": "failed_probe", "provider": "google"}

        calls.reset_mock()
        for minutes in (4, 6):
            precheck._run_cycle(now_utc=first + timedelta(minutes=minutes))
            assert path.read_bytes() == recorded
        assert [entry[0] for entry in calls.mock_calls] == ["tomtom", "tomtom"]


def test_held_google_recovers_after_tomtom_timeout(state_root, monkeypatch):
    _seed_leave_by_flight(last_polled_at="2026-05-18T15:40:00Z")
    first = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
    backup = TomTomClient("fixture")
    maps = MapsClient("fixture", tomtom=backup)
    calls = MagicMock()
    calls.google.side_effect = [
        precheck.MapsError("OVER_QUERY_LIMIT", "fixture quota"),
        TravelTime(600, 600, 1.0, 10000, "origin", "airport", "google"),
    ]
    calls.tomtom.side_effect = [
        TravelTime(480, 480, 1.0, 10000, "origin", "airport", "tomtom"),
        urllib.error.URLError(TimeoutError()),
    ]
    monkeypatch.setattr(maps, "_google_travel_time", calls.google)
    monkeypatch.setattr(backup, "travel_time", calls.tomtom)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    monkeypatch.setattr(precheck, "resolve_effective_home", lambda address, **kwargs: address)

    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight(
            computed_status="check_in_open", dep_time="2026-05-18T16:21:00Z"
        )
        precheck._run_cycle(now_utc=first)
        events = precheck._run_cycle(now_utc=first + timedelta(minutes=2))

    assert [entry[0] for entry in calls.mock_calls] == ["google", "tomtom", "tomtom", "google"]
    (notice,) = [item["event"] for item in events if item["event"]["reason"] == "time_to_leave"]
    assert datetime.fromisoformat(notice["leave_by"]) == first + timedelta(minutes=2)
    assert json.loads((state_root / "maps-quota.json").read_bytes())["flights"] == {}


def test_both_cooling_probes_once_per_poll_and_timeout_does_not_extend(state_root, monkeypatch):
    _seed_leave_by_flight(last_polled_at="2026-05-18T15:40:00Z")
    first = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
    backup = TomTomClient("fixture")
    maps = MapsClient("fixture", tomtom=backup)
    google = MagicMock(
        side_effect=[
            precheck.MapsError("OVER_QUERY_LIMIT", "fixture quota"),
            urllib.error.URLError(TimeoutError()),
        ]
    )
    tomtom = MagicMock(
        side_effect=[
            urllib.error.HTTPError("https://fixture.invalid", 429, "rate limited", Message(), None),
            TravelTime(1800, 1800, 1.0, 10000, "origin", "airport", "tomtom"),
        ]
    )
    monkeypatch.setattr(maps, "_google_travel_time", google)
    monkeypatch.setattr(backup, "travel_time", tomtom)
    monkeypatch.setattr(precheck, "_maybe_maps_client", lambda: maps)
    path = state_root / "maps-quota.json"

    def row():
        return json.loads(path.read_bytes())["flights"]["12345"]

    with patch("precheck.ByAirClient.from_env") as client:
        client.return_value.get_flight.return_value = _bna_flight(computed_status="check_in_open")
        precheck._run_cycle(now_utc=first)
        expiry = (first + timedelta(minutes=30)).isoformat()
        assert row()["deadlines"] == {"google": expiry, "tomtom": expiry}
        assert (google.call_count, tomtom.call_count) == (1, 1)

        precheck._run_cycle(now_utc=first + timedelta(minutes=2))
        assert (google.call_count, tomtom.call_count) == (2, 1)
        assert row()["deadlines"] == {"google": expiry, "tomtom": expiry}
        assert row()["hint"] == {"kind": "failed_probe", "provider": "google"}

        precheck._run_cycle(now_utc=first + timedelta(minutes=4))
        assert (google.call_count, tomtom.call_count) == (2, 2)
        assert row()["deadlines"] == {"google": expiry}


@pytest.mark.parametrize(
    ("day", "reset_hour"),
    [("2026-05-18", 7), ("2026-12-08", 8)],
)
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
def test_persisted_google_daily_hold_expires_at_pacific_midnight(
    state_root, monkeypatch, day, reset_hour, legacy
):
    import maps_client

    reset = datetime.fromisoformat(day).replace(tzinfo=UTC, hour=reset_hour) + timedelta(days=1)
    clock = MagicMock(return_value=day)
    monkeypatch.setattr(maps_client, "pacific_day", clock)
    daily_dir = state_root / "shared"
    monkeypatch.setattr(maps_client, "state_dir", lambda: daily_dir)
    assert MapsDaily(daily_dir / "maps-daily.sqlite3").hold(day)

    google = TravelTime(600, 600, 1.0, 10000, "home", "airport", "google")
    fetch = MagicMock()
    monkeypatch.setattr(maps_client, "_get_json", fetch)
    monkeypatch.setattr(MapsClient, "_parse", MagicMock(return_value=google))
    backup = TomTomClient("fixture")
    tomtom = TravelTime(900, 900, 1.0, 10000, "home", "airport", "tomtom")
    monkeypatch.setattr(backup, "travel_time", MagicMock(return_value=tomtom))

    def query(now):
        return precheck._query_maps_with_quota(
            MapsClient("fixture", tomtom=backup, caller="flight-assist"),
            precheck.MapsQuotaStore.load(),
            12345,
            "a" * 64,
            "home",
            "airport",
            now,
            reset + timedelta(hours=1),
        )

    path = state_root / "maps-quota.json"
    assert query(reset - timedelta(minutes=5)) is tomtom
    assert json.loads(path.read_bytes())["flights"]["12345"]["deadlines"] == {
        "google": reset.isoformat()
    }
    fetch.assert_not_called()

    if legacy:
        # A pre-fix poll at 23:55 persisted a full 30-minute cooldown.
        data = json.loads(path.read_bytes())
        data["schema_version"] = 1
        row = data["flights"]["12345"]
        row["schema_version"] = 1
        row["deadlines"]["google"] = (reset + timedelta(minutes=25)).isoformat()
        path.write_text(json.dumps(data))

    clock.return_value = (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
    assert query(reset + timedelta(minutes=5)) is google
    fetch.assert_called_once()
    assert json.loads(path.read_bytes())["flights"] == {}
