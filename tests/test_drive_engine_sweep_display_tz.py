"""Seam test: `_run_sweep` hands the operator's zone to the meeting planner (#301).

`meeting_desired_blocks(display_tz=...)` and the apply render are unit-tested in
their own files, but the one production line that reads the operator zone and
passes it on lives inside `_run_sweep`, which builds its live clients inline.
Copilot on #308 asked for that wiring to be pinned, deferred here (#311).

Every live client `_run_sweep` constructs is stubbed at its source module, so
the sweep runs end to end over an empty itinerary and an empty calendar. The
test captures the `display_tz` the meeting planner receives for an available
reader result and for `None`. The sweep's clock is frozen at a fixed instant
(`reconcile_sweep.datetime`), so its scan and calendar windows never depend on
the day the suite runs.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from collections import Counter
from datetime import UTC, datetime, timedelta, tzinfo
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from urllib.parse import parse_qs, urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "skills" / "travel-core"))
sys.path.insert(0, str(REPO_ROOT / "skills" / "flight-assist"))
sys.path.insert(0, str(REPO_ROOT / "skills" / "drive-engine"))

import byair_client  # noqa: E402
import fetch_events  # noqa: E402
import google_calendar_client  # noqa: E402
import maps_client  # noqa: E402
import operator_tz  # noqa: E402
import reconcile_sweep  # noqa: E402
import skip_state  # noqa: E402
import state  # noqa: E402
import trip_origin  # noqa: E402
from calendar_apply import build_create_args, build_patch_args  # noqa: E402
from operator_tz import OperatorTz  # noqa: E402
from reconcile import DesiredBlock, ReconcilePlan  # noqa: E402


class _FrozenDatetime(datetime):
    """`datetime` whose `now()` is a fixed instant: 2026-09-11 13:00 UTC."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:
        frozen = cls(2026, 9, 11, 13, 0, tzinfo=UTC)
        return frozen if tz is None else frozen.astimezone(tz)


class _EmptyCalendar:
    def find_events(self, _arguments):
        return {"items": []}


class _EmptyFetcher:
    def fetch_window(self, *, time_min, time_max):
        return []


def _stub_live_clients(monkeypatch, reader, state_dir: Path, *, stub_flight_state=True) -> dict:
    """Stub every live dependency of `_run_sweep`; return the capture dict."""
    captured: dict = {}

    # The drive-decision and skip stores resolve through this env var; the
    # sweep's lodging side prunes the decision store on every run, so point
    # both at a throwaway directory, never the deployed state (#312).
    monkeypatch.setenv("DRIVE_PLANNER_STATE_DIR", str(state_dir))
    monkeypatch.setenv("DRIVE_ENGINE_STATE_DIR", str(state_dir))

    # The sweep reads `datetime.now(timezone.utc)` for its windows (policy
    # review on #311: freeze it, whatever the assertions read).
    monkeypatch.setattr(reconcile_sweep, "datetime", _FrozenDatetime)

    # Function-local imports inside `_run_sweep` read these module attributes
    # at call time.
    monkeypatch.setattr(operator_tz, "read_operator_tz", reader)
    if stub_flight_state:
        monkeypatch.setattr(
            state, "read_config_snapshot", lambda: {"home_address": "12 Example St"}
        )
        monkeypatch.setattr(state, "read_active_flights_index_snapshot", lambda: [])
        monkeypatch.setattr(state, "read_flight_state_snapshot", lambda _flight_id: None)
    monkeypatch.setattr(trip_origin, "load_travel_schedule", lambda: [])
    monkeypatch.setattr(skip_state, "load_active_skips", lambda _now: {})

    class Maps:
        distance_matrix_attempts = 0

        def geocode(self, _place):
            raise maps_client.MapsError("ZERO_RESULTS", "Synthetic unknown place")

    monkeypatch.setattr(maps_client.MapsClient, "from_env", classmethod(lambda cls, **_: Maps()))
    monkeypatch.setattr(byair_client.ByAirClient, "from_env", classmethod(lambda cls, **_: None))
    monkeypatch.setattr(google_calendar_client, "GoogleCalendarClient", _EmptyCalendar)
    monkeypatch.setattr(fetch_events, "CalendarFetcher", _EmptyFetcher)

    # Module-level collaborators of the sweep that touch disk or the network.
    monkeypatch.setattr(reconcile_sweep, "load_verdicts", lambda _now: {})
    monkeypatch.setattr(reconcile_sweep, "load_static_facts", lambda: {})
    monkeypatch.setattr(reconcile_sweep, "_live_location_fix", lambda _now, _age: None)
    monkeypatch.setattr(reconcile_sweep, "_boarding_block_end_times", lambda *_args, **_kwargs: [])

    def capture_meeting_blocks(
        meetings,
        *,
        route,
        driving_to,
        display_tz=None,
        booked=None,
        prep_arrival=None,
        prep_unavailable=frozenset(),
        admission=None,
    ):
        captured["display_tz"] = display_tz
        captured["prep_arrival"] = prep_arrival
        captured["prep_unavailable"] = prep_unavailable
        return [], [], []

    def capture_fetch_window(self, *, time_min, time_max):
        captured["window_start"] = time_min
        return []

    monkeypatch.setattr(_EmptyFetcher, "fetch_window", capture_fetch_window)

    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", capture_meeting_blocks)
    monkeypatch.setattr(
        reconcile_sweep,
        "build_plan",
        lambda **_kwargs: SimpleNamespace(
            plan=ReconcilePlan(), skipped=(), held=(), origin_sources=()
        ),
    )
    monkeypatch.setattr(
        reconcile_sweep, "finish_sweep", lambda *_args, **_kwargs: {"wake_agent": False, "data": {}}
    )
    return captured


def _stub_index_sweep(monkeypatch, tmp_path, events):
    """Run real planning and apply with local Flight Assist state and a fake calendar."""
    import calendar_apply

    real_meetings, real_build, real_finish = (
        reconcile_sweep.meeting_desired_blocks,
        reconcile_sweep.build_plan,
        reconcile_sweep.finish_sweep,
    )
    _stub_live_clients(monkeypatch, lambda: None, tmp_path, stub_flight_state=False)
    flight_dir = tmp_path / "flight-assist"
    flight_dir.mkdir()
    monkeypatch.setenv("FLIGHT_ASSIST_STATE_DIR", str(flight_dir))
    monkeypatch.delenv("DRIVE_ENGINE_SHADOW", raising=False)
    (flight_dir / "config.json").write_text(
        json.dumps({"schema_version": 9, "home_address": "Fixture Home"}), encoding="utf-8"
    )
    monkeypatch.setattr(trip_origin, "home_airports", lambda: frozenset({"JFK"}))
    monkeypatch.setattr(calendar_apply, "datetime", _FrozenDatetime)
    writes = []

    class Calendar:
        def find_events(self, _arguments):
            return {"items": events}

        def create_event(self, arguments):
            writes.append(("create", arguments))

        def delete_event(self, arguments):
            writes.append(("delete", arguments["event_id"]))

    monkeypatch.setattr(google_calendar_client, "GoogleCalendarClient", Calendar)
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meetings)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build)
    monkeypatch.setattr(reconcile_sweep, "finish_sweep", real_finish)
    return writes


def test_sweep_first_run_without_active_index_creates_tripit_airport_drive(
    monkeypatch, tmp_path, capsys
):
    import home_address
    from block_codec import parse_block

    writes = _stub_index_sweep(monkeypatch, tmp_path, [])
    (tmp_path / "flight-assist" / "config.json").unlink()
    monkeypatch.setattr(home_address, "read_current_home", lambda: "Fixture Home")
    monkeypatch.setattr(
        trip_origin,
        "load_travel_schedule",
        lambda: [
            {
                "type": "Flight",
                "uid": "tripit-xx109",
                "summary": "XX109 JFK to BNA",
                "start": "2026-09-11T17:00:00Z",
                "end": "2026-09-11T19:30:00Z",
            }
        ],
    )
    monkeypatch.setattr(
        reconcile_sweep, "make_route", lambda *_args, **_kwargs: lambda *_: timedelta(minutes=30)
    )

    assert reconcile_sweep.main() == 0
    assert "error" not in json.loads(capsys.readouterr().out)["data"]
    [(action, arguments)] = writes
    assert action == "create"
    block = parse_block({**arguments, "id": "created-airport-drive"})
    assert block is not None
    assert block.kind == "airport_departure"
    assert block.identity == "JFK-BNA-20260911T1700Z"
    assert not (tmp_path / "flight-assist" / "active-flights.json").exists()


@pytest.mark.parametrize(
    ("index", "record", "error", "delete"),
    [
        pytest.param(None, None, None, False, id="absent-index"),
        pytest.param({"schema_version": 8, "flight_ids": []}, None, None, False, id="legacy-index"),
        pytest.param(
            {"schema_version": 10, "flight_ids": []}, None, None, False, id="future-index"
        ),
        pytest.param("{", None, "not valid JSON", False, id="corrupt-index"),
        pytest.param(
            {"schema_version": 9, "flight_ids": [False]},
            None,
            "expected int",
            False,
            id="invalid-id",
        ),
        pytest.param([], None, None, True, id="explicit-empty-index"),
        pytest.param([109], None, "flight-109.json is missing", False, id="missing-flight"),
        pytest.param([109], "{", "not valid JSON", False, id="corrupt-flight"),
        pytest.param([109], '{"schema_version": 8}', "unsupported", False, id="legacy-flight"),
        pytest.param([109], '{"schema_version": 10}', "unsupported", False, id="future-flight"),
    ],
)
def test_sweep_reconciles_airport_block_only_with_complete_indexed_state(
    monkeypatch, tmp_path, capsys, index, record, error, delete
):
    now = _FrozenDatetime.now(UTC)
    block = DesiredBlock(
        "XX109-JFK-BNA-20260911T1700Z",
        "airport_departure",
        "Drive to JFK",
        now + timedelta(hours=1),
        now + timedelta(hours=2),
        "12 Example St",
        "JFK",
        3600,
        now + timedelta(hours=2),
    )
    event = {**build_create_args(block, calendar_id="primary"), "id": "existing-airport-drive"}
    writes = _stub_index_sweep(monkeypatch, tmp_path, [event])
    flight_dir = tmp_path / "flight-assist"
    if isinstance(index, list):
        index = {"schema_version": 9, "flight_ids": index}
    if index is not None:
        (flight_dir / "active-flights.json").write_text(
            index if isinstance(index, str) else json.dumps(index), encoding="utf-8"
        )
    if record is not None:
        (flight_dir / "flight-109.json").write_text(record, encoding="utf-8")
    before = {path.name: path.read_bytes() for path in flight_dir.iterdir()}

    assert reconcile_sweep.main() == 0
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert writes == ([("delete", "existing-airport-drive")] if delete else [])
    if error is None:
        assert "error" not in payload["data"]
        if not delete:
            warning = payload["data"]["flight_index_warning"]
            assert "Wait for the next sync-tripit sync" in warning
            assert "Diagnose a failed precheck run" in warning
    else:
        assert payload["wake_agent"] is False
        assert error in payload["data"]["error"]
        assert "Wait for the next sync-tripit sync" in payload["data"]["error"]
        assert "Diagnose a failed precheck run" in payload["data"]["error"]
        assert payload["data"]["error"] in output.err
    assert {path.name: path.read_bytes() for path in flight_dir.iterdir()} == before


@pytest.mark.parametrize("version", [8, 9])
def test_sweep_applies_meeting_drives_without_rewriting_config(
    monkeypatch, tmp_path, capsys, version
):
    from block_codec import parse_block
    from conference_attendance import DEFAULT_VENUE_RADIUS_METERS

    writes = _stub_index_sweep(monkeypatch, tmp_path, [])
    path = tmp_path / "flight-assist" / "config.json"
    before = f'{{ "schema_version": {version}, "home_address": "Fixture Home" }}\n'.encode()
    path.write_bytes(before)
    os.utime(path, (1_600_000_000, 1_600_000_000))
    mtime = path.stat().st_mtime_ns
    monkeypatch.setattr(
        _EmptyFetcher,
        "fetch_window",
        lambda self, **_: [
            {
                "id": "downtown",
                "summary": "Downtown meeting",
                "location": "42 Example Ave",
                "start": {"dateTime": "2026-09-11T18:00:00Z"},
                "end": {"dateTime": "2026-09-11T19:00:00Z"},
            }
        ],
    )
    monkeypatch.setattr(
        reconcile_sweep, "make_route", lambda *_args, **_kwargs: lambda *_: timedelta(minutes=40)
    )
    radii = []
    real_attendance_nearby = reconcile_sweep.attendance_nearby

    def record_radius(events, attendances, maps, radius, *, quota_unknown=None):
        radii.append(radius)
        return real_attendance_nearby(
            events, attendances, maps, radius, quota_unknown=quota_unknown
        )

    monkeypatch.setattr(reconcile_sweep, "attendance_nearby", record_radius)

    assert reconcile_sweep.main() == 0
    assert "error" not in json.loads(capsys.readouterr().out)["data"]
    assert radii == [DEFAULT_VENUE_RADIUS_METERS]
    assert [action for action, _ in writes] == ["create", "create"]
    blocks = {}
    for i, (_, arguments) in enumerate(writes):
        block = parse_block({**arguments, "id": f"created-drive-{i}"})
        assert block is not None
        assert block.identity == "downtown"
        blocks[block.kind] = (block.origin, block.destination)
    assert blocks == {
        "meeting_outbound": ("Fixture Home", "42 Example Ave"),
        "meeting_return": ("42 Example Ave", "Fixture Home"),
    }
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == mtime


@pytest.mark.parametrize(
    ("before", "reason", "unreadable"),
    [
        (b'{"schema_version": 7}', "unsupported version", False),
        (b'{"schema_version": 10}', "unsupported version", False),
        (b"{", "not valid JSON", False),
        (b"{}", "missing schema_version", False),
        (b'{"schema_version": 9}', "Permission denied", True),
    ],
)
def test_sweep_holds_before_apply_for_unusable_config(
    monkeypatch, tmp_path, capsys, before, reason, unreadable
):
    writes = _stub_index_sweep(monkeypatch, tmp_path, [])
    path = tmp_path / "flight-assist" / "config.json"
    path.write_bytes(before)
    mtime = path.stat().st_mtime_ns

    if unreadable:
        real_read_text = Path.read_text

        def read_text(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError(f"Permission denied reading {path}")
            return real_read_text(candidate, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

    def unexpected_calendar():
        pytest.fail("Unusable config must stop the sweep before accessing Calendar")

    monkeypatch.setattr(google_calendar_client, "GoogleCalendarClient", unexpected_calendar)

    assert reconcile_sweep.main() == 0
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["wake_agent"] is False
    error = payload["data"]["error"]
    assert reason in error
    assert "config.json" in error and "Flight Assist owner" in error
    assert "restore a known-good compatible config" in error
    assert "upgrade the co-shipped Travel plugin" in error
    assert "sync-tripit" not in error
    assert error in output.err
    assert writes == []
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == mtime


def test_sweep_passes_the_operator_zone_to_the_meeting_planner(monkeypatch, tmp_path):
    zone = OperatorTz(
        tz="America/Chicago", local_now="2026-09-11T08:00:00-05:00", local_date="2026-09-11"
    )
    captured = _stub_live_clients(monkeypatch, lambda: zone, tmp_path)
    assert reconcile_sweep._run_sweep() == {
        "wake_agent": False,
        "data": {"origin_sources": [], "distance_matrix_attempts": 0},
    }
    assert captured["display_tz"] == "America/Chicago"
    # The frozen clock is the one the sweep used for its calendar window.
    assert captured["window_start"] == datetime(2026, 9, 11, 13, 0, tzinfo=UTC)


def test_sweep_passes_none_when_the_reader_has_no_zone(monkeypatch, tmp_path):
    captured = _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    assert reconcile_sweep._run_sweep() == {
        "wake_agent": False,
        "data": {"origin_sources": [], "distance_matrix_attempts": 0},
    }
    assert captured["display_tz"] is None


def test_home_metro_placeholder_routes_meeting_from_current_home(monkeypatch, tmp_path):
    import addresses
    import home_address

    real_meeting_blocks = reconcile_sweep.meeting_desired_blocks
    real_build_plan = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    profile = tmp_path / "user_profile.md"
    profile.write_text(
        "## Addresses\n- schema_version: 2\n"
        "- current_home: 12 Example St\n- home_metro: Nashville, TN\n"
    )
    monkeypatch.setattr(addresses, "profile_path", lambda: profile)
    monkeypatch.setattr(home_address, "read_current_home", lambda: "12 Example St")
    monkeypatch.setattr(state, "read_config_snapshot", lambda: {})
    monkeypatch.setattr(
        trip_origin,
        "load_travel_schedule",
        lambda: [
            {
                "type": "Trip",
                "summary": "Local placeholder",
                "start": "2026-09-11",
                "end": "2026-09-11",
                "location": "NASHVILLE,  TN",
            }
        ],
    )
    monkeypatch.setattr(
        _EmptyFetcher,
        "fetch_window",
        lambda self, **_: [
            {
                "id": "downtown",
                "summary": "Downtown meeting",
                "location": "42 Example Ave",
                "start": {"dateTime": "2026-09-11T18:00:00Z"},
                "end": {"dateTime": "2026-09-11T19:00:00Z"},
            }
        ],
    )
    monkeypatch.setattr(
        reconcile_sweep,
        "make_route",
        lambda _, **_kwargs: lambda origin, dest: timedelta(minutes=40),
    )
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meeting_blocks)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build_plan)
    plans = []
    monkeypatch.setattr(
        reconcile_sweep,
        "finish_sweep",
        lambda plan, *_args, **_kwargs: plans.append(plan) or {"data": {}},
    )

    reconcile_sweep._run_sweep()
    desired = {create.desired.kind: create.desired for create in plans[0].creates}
    outbound = desired["meeting_outbound"]
    returning = desired["meeting_return"]
    assert outbound.origin == "12 Example St"
    assert outbound.destination == "42 Example Ave"
    assert outbound.baseline_seconds == 2400
    assert outbound.start == datetime(2026, 9, 11, 17, 20, tzinfo=UTC)
    assert returning.origin == "42 Example Ave"
    assert returning.destination == "12 Example St"
    assert returning.end == datetime(2026, 9, 11, 19, 40, tzinfo=UTC)


@pytest.mark.route_cache
def test_repeat_sweep_routes_only_changed_new_or_traffic_near_legs(monkeypatch, tmp_path):
    import tesla_planning

    real_meeting_blocks = reconcile_sweep.meeting_desired_blocks
    real_build_plan = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setenv("FLIGHT_ASSIST_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(maps_client, "pacific_day", lambda: "2026-09-11")
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meeting_blocks)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build_plan)

    def unexpected_estimate(*_):
        pytest.fail("A leg without a selected vehicle must not request an estimate")

    monkeypatch.setattr(
        tesla_planning,
        "TeslaPlanning",
        lambda **_: SimpleNamespace(
            vehicle=lambda _: None, estimate=unexpected_estimate, navigation=list
        ),
    )
    now = _FrozenDatetime.now(UTC)

    def meeting(identity, venue, hours):
        start = now + timedelta(hours=hours)
        return {
            "id": identity,
            "summary": identity,
            "location": venue,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=1)).isoformat()},
        }

    event = meeting("one", "First venue", 48)
    events = [event]
    owned = []
    calls = []
    departures = []
    plans = []

    def urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        assert url.path == "/maps/api/distancematrix/json"
        query = parse_qs(url.query)
        origin, dest = query["origins"][0], query["destinations"][0]
        calls.append((origin, dest))
        departures.append(query.get("departure_time"))
        element = {"status": "OK", "duration": {"value": 1800}, "distance": {"value": 1000}}
        return BytesIO(json.dumps({"status": "OK", "rows": [{"elements": [element]}]}).encode())

    monkeypatch.setattr(
        maps_client.MapsClient,
        "from_env",
        classmethod(lambda cls, **kwargs: maps_client.MapsClient("synthetic-key", **kwargs)),
    )
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(_EmptyFetcher, "fetch_window", lambda self, **_: events)
    monkeypatch.setattr(_EmptyCalendar, "find_events", lambda self, _: {"items": owned})
    monkeypatch.setattr(
        reconcile_sweep,
        "finish_sweep",
        lambda plan, *_args, **_kwargs: plans.append(plan) or {"data": {}},
    )

    data = reconcile_sweep._run_sweep()["data"]
    assert data["distance_matrix_attempts"] == 2
    assert data["distance_matrix_daily"] == {
        "pacific_day": "2026-09-11",
        "elements_by_caller": {"drive-engine": 2},
    }
    home = "12 Example St"
    assert calls == [(home, "First venue"), ("First venue", home)]
    assert len(plans[-1].creates) == 2
    owned.extend(
        {"id": entry.desired.kind, **build_create_args(entry.desired, calendar_id="primary")}
        for entry in plans[-1].creates
    )

    class HalfHourLater(_FrozenDatetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=30)

    monkeypatch.setattr(reconcile_sweep, "datetime", HalfHourLater)
    calls.clear()
    assert reconcile_sweep._run_sweep()["data"]["distance_matrix_attempts"] == 0
    assert calls == []
    assert plans[-1].is_noop

    events[:] = [meeting("one", "First venue", 54)]
    assert reconcile_sweep._run_sweep()["data"]["distance_matrix_attempts"] == 2
    assert calls == [(home, "First venue"), ("First venue", home)]
    assert len(plans[-1].updates) == 2
    events[:] = [event]

    class InTrafficHorizon(_FrozenDatetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(hours=46)

    monkeypatch.setattr(reconcile_sweep, "datetime", InTrafficHorizon)
    calls.clear()
    departures.clear()
    assert reconcile_sweep._run_sweep()["data"]["distance_matrix_attempts"] == 1
    assert calls == [(home, "First venue")]
    assert departures == [["now"]]

    class StillInTrafficHorizon(InTrafficHorizon):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=15)

    monkeypatch.setattr(reconcile_sweep, "datetime", StillInTrafficHorizon)
    calls.clear()
    assert reconcile_sweep._run_sweep()["data"]["distance_matrix_attempts"] == 0
    assert calls == []

    monkeypatch.setattr(reconcile_sweep, "datetime", HalfHourLater)
    calls.clear()
    events[:] = [meeting("one", "Moved venue", 48), meeting("two", "New venue", 72)]
    assert reconcile_sweep._run_sweep()["data"]["distance_matrix_attempts"] == 4
    assert calls == [
        (home, "Moved venue"),
        ("Moved venue", home),
        (home, "New venue"),
        ("New venue", home),
    ]
    assert len(plans[-1].creates) == len(plans[-1].updates) == 2
    assert not plans[-1].deletes

    calls.clear()
    events.clear()
    assert reconcile_sweep._run_sweep()["data"]["distance_matrix_attempts"] == 0
    assert calls == []
    assert {item.event_id for item in plans[-1].deletes} == {"meeting_outbound", "meeting_return"}


def _overlap_sweep(monkeypatch, tmp_path, events, minutes, driving=()):
    """Run `_run_sweep` over `events` (id, location, start hour, end hour on
    2026-09-11 UTC) with `minutes(origin, dest)` routes; return the meeting
    creates as (identity, kind) and the meeting holds as (identity, kind)."""
    from datetime import timedelta

    import home_address

    real_meeting_blocks = reconcile_sweep.meeting_desired_blocks
    real_build_plan = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(home_address, "read_current_home", lambda: "12 Example St")
    monkeypatch.setattr(state, "read_config_snapshot", lambda: {})
    monkeypatch.setattr(trip_origin, "load_travel_schedule", lambda: [])
    monkeypatch.setattr(reconcile_sweep, "driving_trips", lambda *_args, **_kwargs: list(driving))

    def timed(event_id, location, start, end):
        return {
            "id": event_id,
            "summary": event_id,
            "location": location,
            "start": {"dateTime": f"2026-09-11T{start}:00Z"},
            "end": {"dateTime": f"2026-09-11T{end}:00Z"},
        }

    monkeypatch.setattr(
        _EmptyFetcher, "fetch_window", lambda self, **_: [timed(*event) for event in events]
    )
    monkeypatch.setattr(
        reconcile_sweep,
        "make_route",
        lambda _, **_kwargs: (
            lambda origin, dest: (
                None if (m := minutes(origin, dest)) is None else timedelta(minutes=m)
            )
        ),
    )
    held = []

    def meeting_blocks(*args, **kwargs):
        out = real_meeting_blocks(*args, **kwargs)
        held.extend(out[2])
        return out

    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", meeting_blocks)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build_plan)
    plans = []
    monkeypatch.setattr(
        reconcile_sweep,
        "finish_sweep",
        lambda plan, *_args, **_kwargs: plans.append(plan) or {"data": {}},
    )

    reconcile_sweep._run_sweep()
    ids = {event[0] for event in events}
    creates = {
        (c.desired.identity, c.desired.kind) for c in plans[0].creates if c.desired.identity in ids
    }
    return creates, [h.key for h in held if h.identity in ids]


def test_sweep_an_overlapping_meeting_too_far_to_reach_blocks_no_drive(monkeypatch, tmp_path):
    """#391 Amendments 4-5: a home meeting 10h40 from the anchor, past
    ROAD_TRIP_MAX, gets no planned drive, so it is no overlap member: the
    local meeting it overlaps keeps both drives and no overlap notice is held."""
    creates, held = _overlap_sweep(
        monkeypatch,
        tmp_path,
        [
            ("downtown", "42 Example Ave", "18:00", "19:00"),
            ("far", "Far City Office", "18:00", "19:00"),
        ],
        lambda origin, dest: (10 * 60 if "Far City Office" in (origin, dest) else 0) + 40,
    )
    assert creates == {("downtown", "meeting_outbound"), ("downtown", "meeting_return")}
    assert (
        held
        and ("far", "meeting_overlap") not in held
        and ("downtown", "meeting_overlap") not in held
    )


def test_sweep_an_overlap_with_one_unresolved_route_gets_no_drives(monkeypatch, tmp_path):
    """#391 Amendment 6: Maps cannot resolve anchor→far but resolves far→anchor.
    A failed route is unknown, not unreachable, so "far" stays an overlap
    member: no drive for either meeting (never a return from a venue the
    itinerary never reached) and one overlap notice."""
    creates, held = _overlap_sweep(
        monkeypatch,
        tmp_path,
        [
            ("downtown", "42 Example Ave", "18:00", "19:00"),
            ("far", "Far City Office", "18:00", "19:00"),
        ],
        lambda origin, dest: None if dest == "Far City Office" else 40,
    )
    assert creates == set()
    assert held == [("downtown", "meeting_overlap")]


def _atlanta_minutes(origin, dest):
    """Home↔Atlanta 227 min, a road trip; across Atlanta 10 min."""
    return 10 if "Atlanta" in origin and "Atlanta" in dest else 227


_ATLANTA = [
    ("rehearsal", "Venue A, Atlanta", "17:30", "21:00"),
    ("dinner", "Venue B, Atlanta", "18:00", "21:00"),
]


def test_sweep_a_road_trip_overlap_gets_no_drives(monkeypatch, tmp_path):
    """#391 Amendment 5 (verify-7 probe): both meetings are a 3-9 h road trip
    from home, which the engine plans, so they stay overlap members: no drive
    and one overlap notice, never a negative-gap bridge."""
    creates, held = _overlap_sweep(monkeypatch, tmp_path, _ATLANTA, _atlanta_minutes)
    assert creates == set()
    assert held == [("rehearsal", "meeting_overlap")]


def test_sweep_a_driven_trip_overlap_past_road_trip_max_gets_no_drives(monkeypatch, tmp_path):
    """The driving_to exemption (#242): on a trip he drives to, the engine plans
    a drive of any length, so a 10-hour overlap stays the owner's pick."""
    from datetime import timedelta

    from lodging_source import DriveTrip

    day = datetime(2026, 9, 11, tzinfo=UTC)
    trip = DriveTrip(
        key="atl",
        summary="Atlanta",
        hotel="Hotel",
        address="Hotel, Atlanta",
        check_in=day + timedelta(hours=22),
        check_out=day + timedelta(days=2),
        span_start=day,
        span_end=day + timedelta(days=2),
        expires=day + timedelta(days=3),
    )
    creates, held = _overlap_sweep(
        monkeypatch,
        tmp_path,
        _ATLANTA,
        lambda origin, dest: 10 if "Atlanta" in origin and "Atlanta" in dest else 10 * 60,
        driving=[trip],
    )
    assert creates == set()
    assert held == [("rehearsal", "meeting_overlap")]


def _arrival_day_sweep(monkeypatch, tmp_path, *, meeting_start, meeting_end, quota_backup=None):
    """Run `_run_sweep` over a BNA→DEN trip whose hotel checks in after landing."""
    from datetime import timedelta

    real_make_route = reconcile_sweep.make_route
    real_meeting_blocks = reconcile_sweep.meeting_desired_blocks
    real_build_plan = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.delenv("DRIVE_ENGINE_SHADOW", raising=False)
    monkeypatch.setattr(state, "read_config_snapshot", lambda: {"home_address": "12 Example St"})
    monkeypatch.setattr(
        trip_origin,
        "load_travel_schedule",
        lambda: [
            {
                "type": "Trip",
                "summary": "Denver",
                "start": "2026-09-12",
                "end": "2026-09-14",
                "location": "Denver, CO",
            },
            {
                "type": "Flight",
                "uid": "tripit-wn1",
                "summary": "WN1 BNA to DEN",
                "start": "2026-09-12T17:20:00Z",
                "end": "2026-09-12T22:10:00Z",
            },
            {
                "type": "Lodging",
                "summary": "Check-in: Late Hotel",
                "start": "2026-09-13T02:00:00Z",
                "location": "Late Hotel Address",
            },
            {
                "type": "Lodging",
                "summary": "Check-out: Late Hotel",
                "start": "2026-09-14T15:00:00Z",
                "location": "Late Hotel Address",
            },
        ],
    )
    monkeypatch.setattr(
        _EmptyFetcher,
        "fetch_window",
        lambda self, **_: [
            {
                "id": "mtg",
                "summary": "Keynote",
                "location": "Conference Center, Denver",
                "start": {"dateTime": meeting_start.isoformat()},
                "end": {"dateTime": meeting_end.isoformat()},
            }
        ],
    )
    monkeypatch.setattr(
        reconcile_sweep,
        "make_route",
        lambda _, **_kwargs: lambda origin, dest: timedelta(minutes=30),
    )
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meeting_blocks)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build_plan)
    plans = []
    monkeypatch.setattr(
        reconcile_sweep,
        "finish_sweep",
        lambda plan, *_args, **_kwargs: plans.append(plan) or {"data": {}},
    )
    reconcile_sweep._run_sweep()
    if quota_backup is not None:
        # For a return failure, seed the complete existing handoff instead.
        return_failure = quota_backup == "handoff-return"
        owned = [
            {"id": entry.desired.kind, **build_create_args(entry.desired, calendar_id="primary")}
            for entry in plans[0].creates
            if entry.desired.kind.startswith("airport_")
            or (return_failure and entry.desired.kind == "meeting_return")
        ]
        assert any(event["id"] == "airport_arrival" for event in owned)
        return_pair = ("Conference Center, Denver", "Late Hotel Address")
        if return_failure:
            assert {event["id"] for event in owned} >= {"airport_arrival", "meeting_return"}
            assert (
                next(event["location"] for event in owned if event["id"] == "airport_arrival")
                == return_pair[0]
            )
        monkeypatch.setattr(_EmptyCalendar, "find_events", lambda self, _: {"items": owned})
        monkeypatch.setattr(reconcile_sweep, "make_route", real_make_route)
        google_calls, backup_calls = [], []

        def google_response(url, _timeout):
            query = parse_qs(urlsplit(url).query)
            pair = (query["origins"][0], query["destinations"][0])
            google_calls.append(pair)
            if not return_failure or pair == return_pair:
                return {"status": "OVER_QUERY_LIMIT"}
            element = {
                "status": "OK",
                "duration": {"value": 1800},
                "distance": {"value": 1000},
            }
            return {"status": "OK", "rows": [{"elements": [element]}]}

        class Backup(maps_client.TomTomClient):
            def travel_time(self, origin, destination):
                backup_calls.append((origin, destination))
                if (return_failure and (origin, destination) == return_pair) or (
                    quota_backup == "no-route"
                    and any(place.endswith(" airport") for place in (origin, destination))
                ):
                    raise maps_client.MapsError(
                        "TOMTOM_ZERO_RESULTS", "Synthetic no route", definitive_no_route=True
                    )
                return maps_client.TravelTime(1800, None, 1, 1000, origin, destination, "tomtom")

        client = maps_client.MapsClient("offline", tomtom=Backup("offline"))
        monkeypatch.setattr(maps_client, "_get_json", google_response)
        monkeypatch.setattr(
            maps_client.MapsClient, "from_env", classmethod(lambda cls, **_: client)
        )
        held = []
        monkeypatch.setattr(
            reconcile_sweep,
            "finish_sweep",
            lambda plan, *_, **kw: plans.append(plan) or held.extend(kw["held"]) or {"data": {}},
        )
        payload = reconcile_sweep._run_sweep()
        if return_failure:
            assert payload["data"]["distance_matrix_attempts"] == len(google_calls)
            assert google_calls[-1] == return_pair
            assert backup_calls.count(return_pair) == 1
            assert len(plans) == 1  # no second apply, including no rewrite or orphan deletion
            assert payload["data"]["applied"] == {"created": 0, "updated": 0, "deleted": 0}
            return [create.desired for create in plans[0].creates]
        assert payload["data"]["distance_matrix_attempts"] == len(google_calls) == 1
        assert any("DEN airport" in pair for pair in backup_calls)
        assert len(plans) == 2
        assert any(leg.kind == "airport_arrival" for leg in held)
        assert not plans[-1].deletes
        assert {(c.desired.identity, c.desired.kind) for c in plans[-1].creates} == {
            ("mtg", "meeting_outbound"),
            ("mtg", "meeting_return"),
        }
    return [create.desired for create in plans[0].creates]


def test_sweep_arrival_day_meeting_before_check_in_drives_from_and_to_the_hotel(
    monkeypatch, tmp_path
):
    created = _arrival_day_sweep(
        monkeypatch,
        tmp_path,
        meeting_start=datetime(2026, 9, 13, 0, 30, tzinfo=UTC),
        meeting_end=datetime(2026, 9, 13, 1, 30, tzinfo=UTC),
    )
    legs = {b.kind: b for b in created if b.identity == "mtg"}
    assert legs["meeting_outbound"].origin == "Late Hotel Address"
    assert legs["meeting_return"].destination == "Late Hotel Address"
    assert all("Denver, CO" not in (b.origin, b.destination) for b in legs.values())


@pytest.mark.parametrize("quota_backup", ["text-airport", "no-route"])
def test_sweep_keeps_tomtom_meeting_when_airport_route_is_held(monkeypatch, tmp_path, quota_backup):
    _arrival_day_sweep(
        monkeypatch,
        tmp_path,
        meeting_start=datetime(2026, 9, 13, 0, 30, tzinfo=UTC),
        meeting_end=datetime(2026, 9, 13, 1, 30, tzinfo=UTC),
        quota_backup=quota_backup,
    )


@pytest.mark.parametrize("quota_backup", [None, "handoff-return"])
def test_sweep_ongoing_meeting_after_landing_preserves_the_handoff_without_return_evidence(
    monkeypatch, tmp_path, quota_backup
):
    created = _arrival_day_sweep(
        monkeypatch,
        tmp_path,
        meeting_start=datetime(2026, 9, 12, 20, 30, tzinfo=UTC),
        meeting_end=datetime(2026, 9, 12, 23, 45, tzinfo=UTC),
        quota_backup=quota_backup,
    )
    arrival = next(b for b in created if b.kind == "airport_arrival")
    assert arrival.destination == "Conference Center, Denver"
    ret = next(b for b in created if b.identity == "mtg" and b.kind == "meeting_return")
    assert ret.destination == "Late Hotel Address"
    assert not any(b.kind == "meeting_outbound" for b in created)


def test_sweep_reads_owned_attendance_before_meeting_planning(monkeypatch, tmp_path):
    from conference_attendance import record_attendance

    real_meeting_blocks = reconcile_sweep.meeting_desired_blocks
    real_build_plan = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    record_attendance(
        {
            "id": "conference",
            "starts_on": "2026-09-11",
            "ends_on": "2026-09-11",
            "time_zone": "UTC",
            "venue_locations": ["ExampleConf Denver"],
        }
    )
    monkeypatch.setattr(
        _EmptyFetcher,
        "fetch_window",
        lambda self, **_: [
            {
                "id": "native-new-meeting",
                "summary": "Meeting",
                "location": "New Booth - ExampleConf Denver",
                "start": {"dateTime": "2026-09-11T18:00:00Z"},
                "end": {"dateTime": "2026-09-11T19:00:00Z"},
            }
        ],
    )
    calls = []
    monkeypatch.setattr(
        reconcile_sweep, "make_route", lambda _, **_kwargs: lambda o, d: calls.append((o, d))
    )
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meeting_blocks)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build_plan)
    plans = []
    monkeypatch.setattr(
        reconcile_sweep, "finish_sweep", lambda plan, *_a, **_kw: plans.append(plan) or {"data": {}}
    )
    reconcile_sweep._run_sweep()
    assert calls == []
    assert plans[0].creates == ()


def test_unknown_attendance_schema_stops_sweep_before_apply(monkeypatch, tmp_path):
    import pytest
    from conference_attendance import AttendanceError

    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    path = tmp_path / "conference-attendance.json"
    raw = '{"schema_version":3,"attendances":[]}'
    path.write_text(raw)
    calls = []
    monkeypatch.setattr(reconcile_sweep, "finish_sweep", lambda *_a, **_kw: calls.append("apply"))
    with pytest.raises(AttendanceError):
        reconcile_sweep._run_sweep()
    assert calls == []
    assert path.read_text() == raw


@pytest.mark.parametrize(
    ("charging", "repeat_distance_available", "duration_drift"),
    [(True, True, False), (False, True, False), (False, False, False), (False, True, True)],
    ids=["charging", "no-charging", "no-repeat-distance", "30-to-90-minutes"],
)
def test_ev_enabled_sweep_measures_route_distance_on_repeat(
    monkeypatch, tmp_path, charging, repeat_distance_available, duration_drift
):
    import tesla_planning
    from ev_charging import EnergySample
    from maps_client import TravelTime

    real_meetings = reconcile_sweep.meeting_desired_blocks
    real_build = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    settings = {
        "schema_version": 1,
        "stop_minutes": 30,
        "reserve_percent": 10,
        "cold_allowance_percent": 0,
        "highway_allowance_percent": 0,
        "default_vehicle": "Car",
        "event_vehicles": {},
        "person_vehicles": {},
        "event_drivers": {},
        "destination_charges": [],
    }
    monkeypatch.setattr(
        state,
        "read_config_snapshot",
        lambda: {
            "home_address": "12 Example St",
            "ev_planning": settings,
        },
    )
    monkeypatch.setattr(
        _EmptyFetcher,
        "fetch_window",
        lambda self, **_: [
            {
                "id": "long-meeting",
                "summary": "Long meeting",
                "location": "Far venue",
                "start": {"dateTime": "2026-09-11T18:00:00Z"},
                "end": {"dateTime": "2026-09-11T19:00:00Z"},
            }
        ],
    )
    routes = []
    owned = []
    distance_meters = 395000 if charging else 17000
    duration = 10800 if charging else 1800

    class Maps:
        distance_matrix_attempts = 0

        def travel_time(self, origin, destination, **_):
            routes.append((origin, destination))
            return TravelTime(duration, None, 1, distance_meters, origin, destination, "google")

    monkeypatch.setattr(maps_client.MapsClient, "from_env", classmethod(lambda cls, **_: Maps()))
    monkeypatch.setattr(_EmptyCalendar, "find_events", lambda self, _: {"items": owned})
    selectors = []
    departures = []
    unavailable = []

    class Provider:
        def __init__(self, *, now, configured):
            assert configured
            self.now = now

        def vehicle(self, selector):
            selectors.append(selector)
            return "Car"

        def estimate(self, vehicle, distance, departure):
            departures.append((vehicle, distance, departure))
            return EnergySample(vehicle, 75, 0.18, self.now, 90)

        def navigation(self):
            return []

        def unavailable(self):
            unavailable.append(True)

    monkeypatch.setattr(tesla_planning, "TeslaPlanning", Provider)
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meetings)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build)
    plans = []
    monkeypatch.setattr(
        reconcile_sweep, "finish_sweep", lambda plan, *_a, **_kw: plans.append(plan) or {"data": {}}
    )
    reconcile_sweep._run_sweep()
    assert len(plans) == 1 and len(plans[0].creates) == 2
    blocks = {create.desired.kind: create.desired for create in plans[0].creates}
    out = blocks["meeting_outbound"]
    assert out.end == datetime(2026, 9, 11, 18, tzinfo=UTC)
    assert out.baseline_seconds == duration
    assert out.start == out.end - timedelta(seconds=duration, minutes=30 if charging else 0)
    native = build_create_args(out, calendar_id="primary")
    assert ("1 charging stop, ~30 min" in native["description"]) == charging
    assert selectors == ["Car"]
    expected_pairs = [("12 Example St", "Far venue"), ("Far venue", "12 Example St")]
    assert routes == expected_pairs  # distance and duration share the actual Maps results
    assert departures[-1][2] == out.start
    expected_km = 395 if charging else 17
    assert {distance for _, distance, _ in departures} == {expected_km}
    assert not unavailable
    owned.extend(
        {"id": block.kind, **build_create_args(block, calendar_id="primary")}
        for block in blocks.values()
    )

    class HalfHourLater(_FrozenDatetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=30)

    monkeypatch.setattr(reconcile_sweep, "datetime", HalfHourLater)
    # Sweep tests run with the cross-sweep route cache disabled (conftest);
    # tests/test_drive_engine_route_cache.py covers reuse and expiry (#437).
    routes.clear()
    selectors.clear()
    departures.clear()
    if not repeat_distance_available:
        distance_meters = 0  # No usable measured distance, even with a duration.
    if duration_drift:
        duration = 5400
        distance_meters = 23000
        expected_km = 23
    reconcile_sweep._run_sweep()

    assert routes == expected_pairs
    assert selectors == ["Car"]
    if duration_drift:
        assert not plans[-1].creates and not plans[-1].deletes
        patches = {
            update.event_id: build_patch_args(
                update.desired, event_id=update.event_id, calendar_id="primary"
            )
            for update in plans[-1].updates
        }
        assert {
            event_id: (patch["start"]["dateTime"], patch["end"]["dateTime"])
            for event_id, patch in patches.items()
        } == {
            "meeting_outbound": ("2026-09-11T16:30:00+00:00", "2026-09-11T18:00:00+00:00"),
            "meeting_return": ("2026-09-11T19:00:00+00:00", "2026-09-11T20:30:00+00:00"),
        }
        assert all(update.desired.baseline_seconds == 5400 for update in plans[-1].updates)
        assert departures == [("Car", 23, datetime(2026, 9, 11, 16, 30, tzinfo=UTC))]
    else:
        assert plans[-1].is_noop
    if repeat_distance_available:
        assert {distance for _, distance, _ in departures} == {expected_km}
        assert not unavailable
    else:
        assert not departures
        assert unavailable


def test_invalid_ev_preferences_hold_drive_sweep_before_clients(monkeypatch, tmp_path):
    import pytest

    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(
        state,
        "read_config_snapshot",
        lambda: {
            "home_address": "Home",
            "ev_planning": {"schema_version": 99},
        },
    )
    calls = []
    monkeypatch.setattr(
        maps_client.MapsClient, "from_env", classmethod(lambda cls, **_: calls.append("maps"))
    )
    with pytest.raises(ValueError, match="schema 1"):
        reconcile_sweep._run_sweep()
    assert calls == []


@pytest.mark.parametrize("case", ["busy", "clear", "malformed", "fetch_failure"])
def test_no_home_sweep_protects_busy_events_from_airport_charging_extension(
    monkeypatch, tmp_path, capsys, case
):
    from datetime import timedelta

    import home_address
    import tesla_planning
    from ev_charging import EnergySample
    from reconcile import DesiredBlock

    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(state, "read_config_snapshot", lambda: {})
    monkeypatch.setattr(home_address, "read_current_home", lambda: None)
    now = _FrozenDatetime.now(UTC)

    def fetch(_self, **_kwargs):
        if case == "fetch_failure":
            raise google_calendar_client.GoogleCalendarError("synthetic event fetch unavailable")
        if case == "clear":
            return []
        event = {
            "id": "busy",
            "summary": "Appointment",
            "start": {"dateTime": (now + timedelta(hours=3, minutes=10)).isoformat()},
            "end": {"dateTime": (now + timedelta(hours=3, minutes=20)).isoformat()},
        }
        if case == "malformed":
            event.pop("end")
        return [event]

    monkeypatch.setattr(_EmptyFetcher, "fetch_window", fetch)

    class Provider:
        def __init__(self, **_kwargs):
            pass

        def vehicle(self, _selector):
            assert case in {"busy", "clear"}, "No provider reads with unknown protected windows"
            return "Car"

        def estimate(self, *_args):
            return EnergySample("Car", 75, 0.18, now, 90)

        def navigation(self):
            return []

        def unavailable(self):
            pass

    monkeypatch.setattr(tesla_planning, "TeslaPlanning", Provider)
    dep = DesiredBlock(
        "flight",
        "airport_departure",
        "Drive",
        now + timedelta(minutes=30),
        now + timedelta(hours=1),
        "Hotel",
        "AAA",
        1800,
        now + timedelta(hours=1),
    )
    arr = DesiredBlock(
        "flight",
        "airport_arrival",
        "Drive",
        now + timedelta(hours=2),
        now + timedelta(hours=3),
        "BBB",
        "Hotel",
        3600,
        now + timedelta(hours=2),
    )
    actual_adjuster = reconcile_sweep._ev_adjuster

    def adjusted(config, route, distances, clock, busy_windows=(), vehicles=None):
        return actual_adjuster(
            config,
            route,
            {("Hotel", "AAA"): 10, ("BBB", "Hotel"): 395},
            clock,
            busy_windows,
            vehicles,
        )

    monkeypatch.setattr(reconcile_sweep, "_ev_adjuster", adjusted)
    seen = []

    def build(**arguments):
        result, _ = arguments["adjust_drives"]([dep, arr], [], [])
        seen.append(result)
        return SimpleNamespace(plan=ReconcilePlan(), skipped=(), held=(), origin_sources=())

    monkeypatch.setattr(reconcile_sweep, "build_plan", build)
    reconcile_sweep._run_sweep()
    assert len(seen) == 1
    if case == "clear":
        assert seen[0][1].end == arr.end + timedelta(minutes=30)
    else:
        assert seen[0][1] is arr
    if case in {"malformed", "fetch_failure"}:
        assert "protected Calendar windows unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["window", "no-window", "legacy"])
def test_attendance_v2_full_sweep_commute_outside_and_late_airport(monkeypatch, tmp_path, mode):
    """Real sweep/plan/apply pipeline with fixed fake clients; no live Calendar."""
    from datetime import timedelta

    from block_codec import parse_block
    from calendar_apply import apply_plan
    from conference_attendance import record_attendance

    real_meetings, real_build, real_finish = (
        reconcile_sweep.meeting_desired_blocks,
        reconcile_sweep.build_plan,
        reconcile_sweep.finish_sweep,
    )
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(trip_origin, "home_airports", lambda: frozenset({"BNA"}))
    intake = {
        "schema_version": 2,
        "id": "synthetic-occurrence",
        "starts_on": "2026-09-11",
        "ends_on": "2026-09-11",
        "time_zone": "UTC",
        "venue_locations": ["SyntheticConf"],
        "venue_location": "100 Venue Street",
        "days": [
            {
                "date": "2026-09-11",
                "onsite_from": "14:00",
                "onsite_to": "17:00",
                "source": "owner",
                "source_ref": None,
            }
        ],
    }
    if mode == "no-window":
        intake["days"] = []
    elif mode == "legacy":
        for key in ("schema_version", "venue_location", "days"):
            intake.pop(key)
    record_attendance(intake)
    monkeypatch.setattr(
        trip_origin,
        "load_travel_schedule",
        lambda: [
            {
                "type": "Trip",
                "summary": "Synthetic trip",
                "location": "Example City",
                "start": "2026-09-10",
                "end": "2026-09-12",
            },
            {
                "type": "Lodging",
                "summary": "Check-in: Hotel",
                "location": "200 Hotel Street",
                "start": "2026-09-10T15:00:00Z",
            },
            {
                "type": "Lodging",
                "summary": "Check-out: Hotel",
                "location": "200 Hotel Street",
                "start": "2026-09-11T15:00:00Z",
            },
            {
                "type": "Flight",
                "summary": "AA1 LGA to BNA",
                "uid": "native-synthetic-segment",
                "start": "2026-09-11T23:00:00Z",
                "end": "2026-09-12T01:00:00Z",
            },
        ],
    )
    events = [
        {
            "id": "native-booth",
            "summary": "Meeting",
            "location": "Booth - SyntheticConf",
            "start": {"dateTime": "2026-09-11T14:00:00Z"},
            "end": {"dateTime": "2026-09-11T14:20:00Z"},
        },
        {
            "id": "native-outside",
            "summary": "Outside appointment",
            "location": "300 Outside Street",
            "start": {"dateTime": "2026-09-11T16:00:00Z"},
            "end": {"dateTime": "2026-09-11T16:30:00Z"},
        },
    ]
    if mode == "window":
        events[0]["location"] = "Room 52A"

        class CampusMaps:
            distance_matrix_attempts = 0

            def travel_time(self, origin, destination, **_):
                meters = {"Room 52A": 200, "300 Outside Street": 2200}[destination]
                return maps_client.TravelTime(60, 60, 1.0, meters, origin, destination, "google")

        monkeypatch.setattr(
            maps_client.MapsClient, "from_env", classmethod(lambda cls, **_: CampusMaps())
        )
    monkeypatch.setattr(_EmptyFetcher, "fetch_window", lambda self, **_: events)
    monkeypatch.setattr(
        reconcile_sweep, "make_route", lambda *_a, **_k: lambda o, d: timedelta(minutes=30)
    )
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meetings)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build)

    def observe_finish(plan, skipped, **kwargs):
        def apply_frozen(plan, **options):
            return apply_plan(plan, creation_clock=lambda: _FrozenDatetime.now(UTC), **options)

        return real_finish(plan, skipped, apply=apply_frozen, **kwargs)

    monkeypatch.setattr(reconcile_sweep, "finish_sweep", observe_finish)

    class Calendar:
        rows: list[dict] = []
        mutations: list[str] = []

        def find_events(self, _arguments):
            return {"items": list(self.rows)}

        def create_event(self, args):
            native = {**args, "id": f"created-{len(self.rows)}"}
            self.rows.append(native)
            self.mutations.append("create")
            return native

        def update_event(self, _arguments):
            raise AssertionError("unchanged second sweep must not update")

        def delete_event(self, _arguments):
            raise AssertionError("unchanged second sweep must not delete")

    monkeypatch.setattr(google_calendar_client, "GoogleCalendarClient", Calendar)
    first = reconcile_sweep._run_sweep()
    blocks = [parse_block(e) for e in Calendar.rows]
    assert all(b is not None for b in blocks)
    by_kind = {}
    for b in blocks:
        assert b is not None
        by_kind.setdefault(b.kind, []).append(b)
    assert "attendance_return" not in by_kind
    if mode == "window":
        assert len(by_kind["attendance_outbound"]) == 1
        assert by_kind["attendance_outbound"][0].origin == "200 Hotel Street"
        assert by_kind["attendance_outbound"][0].destination == "100 Venue Street"
        assert by_kind["meeting_outbound"][0].origin == "100 Venue Street"
        assert by_kind["airport_departure"][0].origin == "100 Venue Street"
        assert by_kind["airport_departure"][0].anchor > datetime(2026, 9, 11, 17, tzinfo=UTC)
        assert not any(b is not None and b.destination == "200 Hotel Street" for b in blocks)
        assert "Outside appointment" in first["data"]["message"]
    elif mode == "legacy":
        assert "attendance_outbound" not in by_kind
        assert by_kind["meeting_outbound"][0].origin == "200 Hotel Street"
        assert by_kind["airport_departure"][0].origin == "200 Hotel Street"
        assert all(b is not None and b.identity != "native-booth" for b in blocks)
    else:
        assert "attendance_outbound" not in by_kind and "airport_departure" not in by_kind
        assert by_kind["meeting_outbound"][0].identity == "native-booth"
        assert by_kind["meeting_outbound"][0].origin == "200 Hotel Street"
        assert all(b is not None and b.identity != "native-outside" for b in blocks)
    before = list(Calendar.mutations)
    second = reconcile_sweep._run_sweep()
    assert Calendar.mutations == before
    assert second["data"]["message"] is None


@pytest.mark.parametrize(
    "first_proximity",
    ["google", "unknown", "zero-results", "tomtom", "unknown-with-backup", "unknown-with-tomtom"],
)
def test_attendance_and_bridge_share_route_evidence_only_within_a_sweep(
    monkeypatch, tmp_path, first_proximity
):
    from conference_attendance import record_attendance

    real_meetings = reconcile_sweep.meeting_desired_blocks
    real_build = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(trip_origin, "home_airports", lambda: frozenset())
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meetings)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build)

    home, venue, office = "12 Example St", "100 Venue Street", "300 Outside Street"
    outbound, returning = (venue, office), (office, venue)
    record_attendance(
        {
            "schema_version": 2,
            "id": "synthetic-occurrence",
            "starts_on": "2026-09-11",
            "ends_on": "2026-09-11",
            "time_zone": "UTC",
            "venue_locations": ["SyntheticConf"],
            "venue_location": venue,
            "days": [
                {
                    "date": "2026-09-11",
                    "onsite_from": "14:00",
                    "onsite_to": "21:00",
                    "source": "owner",
                    "source_ref": None,
                }
            ],
        }
    )
    onsite_end = "2026-09-11T15:45:00Z"
    events = [
        {
            "id": "onsite",
            "summary": "Conference session",
            "location": "SyntheticConf",
            "start": {"dateTime": "2026-09-11T15:00:00Z"},
            "end": {"dateTime": onsite_end},
        },
        {
            "id": "office",
            "summary": "Client appointment",
            "location": office,
            "start": {"dateTime": "2026-09-11T16:00:00Z"},
            "end": {"dateTime": "2026-09-11T17:00:00Z"},
        },
    ]
    monkeypatch.setattr(_EmptyFetcher, "fetch_window", lambda self, **_: events)
    fallback_calls = []

    class Backup(maps_client.TomTomClient):
        def travel_time(self, origin, destination):
            fallback_calls.append((origin, destination))
            if first_proximity == "unknown-with-backup":
                raise maps_client.MapsError("TOMTOM_ZERO_RESULTS", "No TomTom route")
            return maps_client.TravelTime(250, 360, 1.44, 950, origin, destination, "tomtom")

    # Reuse the underlying client deliberately. The memo must belong to the sweep.
    backup_succeeds = first_proximity in ("tomtom", "unknown-with-tomtom")
    has_backup = backup_succeeds or first_proximity == "unknown-with-backup"
    backup = Backup("offline") if has_backup else None
    client = maps_client.MapsClient("offline", tomtom=backup)
    monkeypatch.setattr(maps_client.MapsClient, "from_env", classmethod(lambda cls, **_: client))
    calls = []
    traffic = {outbound: 480, returning: 660, (home, venue): 840, (venue, home): 960}

    def google_response(url, timeout):
        query = parse_qs(urlsplit(url).query)
        assert query["departure_time"] == ["now"]
        pair = (query["origins"][0], query["destinations"][0])
        calls.append(pair)
        if reject_proximity and pair == outbound and calls.count(outbound) == 1:
            if first_proximity in ("zero-results", "tomtom"):
                return {"status": "OK", "rows": [{"elements": [{"status": "ZERO_RESULTS"}]}]}
            return {"status": "UNKNOWN_ERROR"}
        element = {
            "status": "OK",
            "distance": {"value": 950},
            "duration": {"value": 300},
            "duration_in_traffic": {"value": traffic[pair]},
        }
        return {"status": "OK", "rows": [{"elements": [element]}]}

    monkeypatch.setattr(maps_client, "_get_json", google_response)
    plans = []
    monkeypatch.setattr(
        reconcile_sweep,
        "finish_sweep",
        lambda plan, *_, held, **_kw: plans.append((plan, held)) or {"data": {}},
    )

    for sweep, seconds in enumerate((480, 600)):
        traffic[outbound] = seconds
        reject_proximity = sweep == 0 and first_proximity != "google"
        calls.clear()
        fallback_calls.clear()
        attempts_before = client.distance_matrix_attempts
        payload = reconcile_sweep._run_sweep()["data"]
        assert Counter(calls) == dict.fromkeys(traffic, 1)
        assert payload["distance_matrix_attempts"] - attempts_before == len(calls)
        assert fallback_calls == ([outbound] if reject_proximity and backup is not None else [])
        plan, held = plans[-1]
        drives = {c.desired.kind: c.desired for c in plan.creates if c.desired.identity == "office"}
        if reject_proximity and not backup_succeeds:
            assert "meeting_outbound" not in drives
            (bridge,) = held
            assert bridge.key == ("office", "meeting_outbound")
            assert bridge.not_before == datetime.fromisoformat(onsite_end)
            assert bridge.reason.endswith("bridge: route failed")
        else:
            assert not held
            drive = drives["meeting_outbound"]
            assert (drive.origin, drive.destination) == outbound
            assert drive.earliest_start == datetime.fromisoformat(onsite_end)
            assert drive.baseline_seconds == (360 if reject_proximity else seconds)
        drive = drives["meeting_return"]
        assert (drive.origin, drive.destination) == returning
        assert drive.baseline_seconds == 660


@pytest.mark.parametrize(
    ("exact_alias", "change", "refuse"),
    [
        (True, None, None),
        (False, None, None),
        (False, None, "room"),
        (False, "no saved verdict", "hotel"),
        (True, "address", None),
        (True, "check-in day", None),
        (True, "missing verdict and Maps error", None),
        (True, "anchor appointment", None),
        (True, "new first stop", None),
        (True, "same-hotel Maps error", None),
    ],
)
def test_warm_sweep_routes_only_needed_evidence(monkeypatch, tmp_path, exact_alias, change, refuse):
    import conference_attendance
    from conference_attendance import Attendance, AttendanceDay
    from drive_decision import VERDICT_FLY, load_verdicts
    from trip_key import trip_key

    real_meetings = reconcile_sweep.meeting_desired_blocks
    real_build = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(trip_origin, "home_airports", lambda: frozenset())
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meetings)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build)
    monkeypatch.setattr(reconcile_sweep, "load_verdicts", load_verdicts)
    monkeypatch.setattr(reconcile_sweep._EVVehicles, "vehicle", lambda *_: None)

    home, hotel, room = "12 Example St", "Hotel address", "Conference room"
    first_stop = "Off-site venue"
    lodging_only = change in ("address", "check-in day")
    row = Attendance(
        id="conference",
        starts_on="2026-09-12",
        ends_on="2026-09-12",
        time_zone="UTC",
        venue_locations=(room if exact_alias else "Main hall",),
        schema_version=2,
        venue_location=hotel,
        days=(AttendanceDay("2026-09-12", "14:00", "20:00", "owner", None),),
    )
    monkeypatch.setattr(
        conference_attendance, "load_attendances", lambda: () if lodging_only else (row,)
    )
    schedule = [
        {"type": "Trip", "summary": "Conference", "start": "2026-09-12", "end": "2026-09-13"},
        {
            "type": "Lodging",
            "summary": "Check-in: Hotel",
            "location": hotel,
            "start": "2026-09-12T12:00:00Z",
        },
        {
            "type": "Lodging",
            "summary": "Check-out: Hotel",
            "location": hotel,
            "start": "2026-09-13T12:00:00Z",
        },
    ]
    monkeypatch.setattr(trip_origin, "load_travel_schedule", lambda: schedule)
    event = {
        "id": "talk",
        "summary": "Session",
        "location": room,
        "start": {"dateTime": "2026-09-12T16:00:00Z"},
        "end": {"dateTime": "2026-09-12T17:00:00Z"},
    }
    events = [] if lodging_only else [event]
    monkeypatch.setattr(_EmptyFetcher, "fetch_window", lambda self, **_: events)
    owned, plans, calls = [], [], []
    skipped = []
    held = []
    monkeypatch.setattr(_EmptyCalendar, "find_events", lambda self, _: {"items": owned})

    def finish(plan, diagnostics, *_, **kwargs):
        plans.append(plan)
        skipped[:] = diagnostics
        held[:] = kwargs["held"]
        return {"data": {}}

    monkeypatch.setattr(reconcile_sweep, "finish_sweep", finish)
    monkeypatch.setattr(
        maps_client.MapsClient,
        "from_env",
        classmethod(lambda cls, **_: maps_client.MapsClient("offline")),
    )

    fail_outbound = False
    fresh_outbound = None

    def google_response(url, timeout):
        query = parse_qs(urlsplit(url).query)
        pair = (query["origins"][0], query["destinations"][0])
        calls.append(pair)
        if fail_outbound and pair == (home, hotel):
            return {"status": "UNKNOWN_ERROR"}
        seconds, meters = {(hotel, hotel): (0, 0), (hotel, room): (30, 150)}.get(pair, (1800, 1000))
        if len(plans) == 1 and change == "new first stop":
            if pair == (home, hotel):
                seconds = 8 * 3600  # warm classification now says fly
            elif pair == (first_stop, hotel):
                seconds = 10 * 3600  # only a confirmed driven trip bypasses this cap
        if pair == fresh_outbound:
            seconds = 2400
        element = {
            "status": "OK",
            "duration": {"value": seconds},
            "distance": {"value": meters},
        }
        return {"status": "OK", "rows": [{"elements": [element]}]}

    monkeypatch.setattr(maps_client, "_get_json", google_response)
    reconcile_sweep._run_sweep()
    assert len(plans[-1].creates) == 2  # only the trip's outer legs
    owned.extend(
        {"id": entry.desired.kind, **build_create_args(entry.desired, calendar_id="primary")}
        for entry in plans[-1].creates
    )

    class HalfHourLater(_FrozenDatetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=30)

    monkeypatch.setattr(reconcile_sweep, "datetime", HalfHourLater)
    expected = [] if exact_alias else [(hotel, room)]
    if change == "address":
        schedule[1]["location"] = "Moved hotel address"
        schedule[2]["location"] = "Moved hotel address"
        expected = [(home, "Moved hotel address"), ("Moved hotel address", home)]
    elif change == "check-in day":
        schedule[1]["start"] = "2026-09-13T10:00:00Z"
        expected = [(home, hotel)]
    elif change == "no saved verdict":
        monkeypatch.setattr(reconcile_sweep, "load_verdicts", lambda _: {})
        expected = [(hotel, room), (home, hotel)]
    elif change == "missing verdict and Maps error":
        monkeypatch.setattr(reconcile_sweep, "load_verdicts", lambda _: {})
        fail_outbound = True
        expected = [(home, hotel)]
    elif change in ("anchor appointment", "new first stop"):
        at_anchor = change == "anchor appointment"
        events.insert(
            0,
            {
                "id": "first-stop",
                "summary": "Hotel appointment" if at_anchor else "Off-site appointment",
                "location": hotel if at_anchor else first_stop,
                "start": {"dateTime": "2026-09-12T13:00:00Z"},
                "end": {"dateTime": "2026-09-12T13:45:00Z"},
            },
        )
        # Trip membership still probes the venues, but an anchor appointment
        # must not force a fresh home-to-hotel classification.
        expected = (
            [(hotel, hotel), (hotel, room)]
            if at_anchor
            else [(home, hotel), (hotel, first_stop), (first_stop, hotel)]
        )
    elif change == "same-hotel Maps error":
        schedule.extend(
            [
                {
                    "type": "Trip",
                    "summary": "Earlier stay",
                    "start": "2026-09-11",
                    "end": "2026-09-11",
                },
                {**schedule[1], "start": "2026-09-11T20:00:00Z"},
                {**schedule[2], "start": "2026-09-11T22:00:00Z"},
            ]
        )
        fail_outbound = True
        expected = [(home, hotel)]
    if lodging_only:
        fresh_outbound = expected[0]

    calls.clear()
    warm = reconcile_sweep._run_sweep()
    if change == "new first stop":
        assert {entry.desired.kind for entry in plans[-1].creates} == {"meeting_outbound"}
        assert {entry.event_id for entry in plans[-1].deletes} == {
            "lodging_outbound",
            "lodging_return",
        }
        assert any(
            leg.key == ("first-stop", "meeting_return") and "missing booking?" in leg.reason
            for leg in held
        )
        verdict = load_verdicts(HalfHourLater.now(UTC))[trip_key("Conference", "2026-09-12")]
        assert verdict.verdict == VERDICT_FLY
    elif change == "same-hotel Maps error":
        assert {leg.key for leg in held if "home→lodging route failed" in leg.reason} == {
            (trip_key(summary, day), kind)
            for summary, day in (("Earlier stay", "2026-09-11"), ("Conference", "2026-09-12"))
            for kind in ("lodging_outbound", "lodging_return")
        }
    assert calls == expected
    assert warm["data"]["distance_matrix_attempts"] == len(expected)
    if lodging_only:
        outbound = next(u.desired for u in plans[-1].updates if u.event_id == "lodging_outbound")
        assert (outbound.origin, outbound.destination) == fresh_outbound
        assert outbound.baseline_seconds == 2400
        assert not plans[-1].deletes
    elif change != "new first stop":
        assert plans[-1].is_noop
    if fail_outbound:
        assert any("home→lodging route failed" in line for line in skipped)

    if refuse is not None:
        # Missing proximity or trip classification can make an existing leg
        # look like an orphan or make a local drive look necessary.
        refused_pair = (hotel, room) if refuse == "room" else (home, hotel)
        prefix = expected[: expected.index(refused_pair) + 1]

        def quota_at_classification(url, timeout):
            query = parse_qs(urlsplit(url).query)
            pair = (query["origins"][0], query["destinations"][0])
            if pair == refused_pair:
                calls.append(pair)
                return {"status": "OVER_QUERY_LIMIT"}
            return google_response(url, timeout)

        monkeypatch.setattr(maps_client, "_get_json", quota_at_classification)
        writes = []
        for name in ("prune", "record_drive_time", "mark_asked", "due_notices"):
            monkeypatch.setattr(reconcile_sweep, name, lambda *args, **kwargs: writes.append(args))
        calls.clear()
        before = len(plans)
        held = reconcile_sweep._run_sweep()
        assert len(plans) == before  # never entered the apply/notice phase
        assert held["data"]["applied"] == {"created": 0, "updated": 0, "deleted": 0}
        assert held["data"]["message"] is None
        assert calls == prefix
        assert held["data"]["distance_matrix_attempts"] == len(prefix)
        assert writes == []

        monkeypatch.setenv("DRIVE_ENGINE_SHADOW", "1")
        shadow = reconcile_sweep._run_sweep()["data"]
        assert shadow["shadow"] is True
        assert shadow["planned"] == {"creates": 0, "updates": 0, "deletes": 0}
        assert shadow["distance_matrix_attempts"] == len(prefix)
        assert len(plans) == before and writes == []


@pytest.mark.parametrize(
    "participation", ["declined", "cancelled", "virtual", "all-day", "date-only-end", "accepted"]
)
@pytest.mark.parametrize("quota", [False, True])
def test_trip_presence_quota_only_blocks_an_in_person_participating_invite(
    monkeypatch, tmp_path, participation, quota
):
    import conference_attendance
    from drive_decision import load_verdicts

    real_meetings = reconcile_sweep.meeting_desired_blocks
    real_build = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.delenv("DRIVE_ENGINE_SHADOW", raising=False)
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meetings)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build)
    monkeypatch.setattr(reconcile_sweep, "load_verdicts", load_verdicts)
    monkeypatch.setattr(reconcile_sweep._EVVehicles, "vehicle", lambda *_: None)
    monkeypatch.setattr(conference_attendance, "load_attendances", lambda: ())
    monkeypatch.setattr(trip_origin, "home_airports", lambda: frozenset())

    home, hotel, venue = "12 Example St", "Hotel address", "Offsite venue"
    check_in = datetime(2026, 9, 12, 14, tzinfo=UTC)
    if participation == "virtual":
        venue = "https://zoom.us/j/123456789"
    schedule = [
        {"type": "Trip", "summary": "Offsite", "start": "2026-09-12", "end": "2026-09-14"},
        {
            "type": "Lodging",
            "summary": "Check-in: Hotel",
            "location": hotel,
            "start": check_in.isoformat(),
        },
        {
            "type": "Lodging",
            "summary": "Check-out: Hotel",
            "location": hotel,
            "start": "2026-09-14T15:00:00Z",
        },
    ]
    invite = {
        "id": "offsite",
        "summary": "Offsite meeting",
        "location": venue,
        "status": "cancelled" if participation == "cancelled" else "confirmed",
        "attendees": [
            {"responseStatus": "declined"},  # Someone else's RSVP doesn't decide participation.
            {
                "self": True,
                "responseStatus": "declined" if participation == "declined" else "accepted",
            },
        ],
        "start": {"dateTime": "2026-09-13T14:00:00Z"},
        "end": {"dateTime": "2026-09-13T15:00:00Z"},
    }
    if participation == "all-day":
        invite.update(start={"date": "2026-09-13"}, end={"date": "2026-09-14"})
    elif participation == "date-only-end":
        # Scan treats either date-only bound as all-day. A timed start alone
        # used to be enough for the trip-presence probe to dispatch.
        invite["end"] = {"date": "2026-09-14"}
    monkeypatch.setattr(trip_origin, "load_travel_schedule", lambda: schedule)
    monkeypatch.setattr(_EmptyFetcher, "fetch_window", lambda self, **_: [invite])

    google_calls, backup_calls = [], []
    plans: list[ReconcilePlan] = []
    owned: list[dict] = []
    monkeypatch.setattr(_EmptyCalendar, "find_events", lambda self, _: {"items": owned})
    presence_pair = (hotel, venue)
    traffic_seconds = 1800

    class Backup(maps_client.TomTomClient):
        def travel_time(self, origin: str, destination: str) -> maps_client.TravelTime:
            pair = (origin, destination)
            backup_calls.append(pair)
            if pair == presence_pair:
                raise maps_client.MapsError(
                    "TOMTOM_ZERO_RESULTS", "Synthetic no route", definitive_no_route=True
                )
            return maps_client.TravelTime(1800, None, 1, 1000, origin, destination, "tomtom")

    monkeypatch.setattr(
        maps_client.MapsClient,
        "from_env",
        classmethod(lambda cls, **_: maps_client.MapsClient("offline", tomtom=Backup("offline"))),
    )

    def google_response(url, _timeout):
        endpoint = urlsplit(url)
        assert endpoint.hostname == "maps.googleapis.com"
        assert endpoint.path == "/maps/api/distancematrix/json"
        query = parse_qs(endpoint.query)
        assert query["departure_time"] == ["now"]
        pair = (query["origins"][0], query["destinations"][0])
        google_calls.append(pair)
        if quota and pair == presence_pair:
            return {"status": "OVER_QUERY_LIMIT"}
        element = {
            "status": "OK",
            "duration": {"value": 1800},
            "duration_in_traffic": {"value": traffic_seconds if pair == (home, hotel) else 1800},
            "distance": {"value": 1000},
        }
        return {"status": "OK", "rows": [{"elements": [element]}]}

    monkeypatch.setattr(maps_client, "_get_json", google_response)

    def finish(plan, *_args, **kwargs):
        assert not kwargs["held"]
        plans.append(plan)
        return {"data": {}}

    monkeypatch.setattr(reconcile_sweep, "finish_sweep", finish)

    def run(at):
        class Clock(_FrozenDatetime):
            @classmethod
            def now(cls, tz=None):
                return at if tz is None else at.astimezone(tz)

        monkeypatch.setattr(reconcile_sweep, "datetime", Clock)
        google_calls.clear()
        backup_calls.clear()
        plans.clear()
        payload = reconcile_sweep._run_sweep()["data"]
        assert payload["distance_matrix_attempts"] == len(google_calls)
        return payload

    now = _FrozenDatetime.now(UTC)
    payload = run(now)
    verdicts = load_verdicts(_FrozenDatetime.now(UTC))
    if participation != "accepted":
        assert len(plans) == len(verdicts) == 1
        assert google_calls == [(home, hotel), (hotel, home)]
        assert backup_calls == []
        assert {
            entry.desired.kind: (entry.desired.origin, entry.desired.destination)
            for entry in plans[0].creates
        } == {
            "lodging_outbound": (home, hotel),
            "lodging_return": (hotel, home),
        }
    elif quota:
        assert google_calls == [(home, hotel), presence_pair]
        assert presence_pair in backup_calls
        assert (hotel, home) in backup_calls  # the lodging legs are still routable
        assert plans == [] and verdicts == {}
        assert payload["applied"] == {"created": 0, "updated": 0, "deleted": 0}
        assert payload["message"] is None
        return
    else:
        assert google_calls == [
            (home, hotel),
            presence_pair,
            (venue, hotel),
            (home, venue),
            (hotel, home),
        ]
        assert backup_calls == []
        assert len(plans) == len(verdicts) == 1
        outbound = next(c.desired for c in plans[0].creates if c.desired.kind == "lodging_outbound")
        assert (outbound.origin, outbound.destination) == (home, venue)

    owned.extend(
        {"id": entry.desired.kind, **build_create_args(entry.desired, calendar_id="primary")}
        for entry in plans[0].creates
    )

    run(now + timedelta(minutes=30))
    assert google_calls == ([(home, hotel), presence_pair] if participation == "accepted" else [])
    assert backup_calls == []
    [warm] = plans
    assert warm.is_noop

    if participation != "accepted":
        traffic_seconds = 2700
        at_boundary = check_in - timedelta(seconds=1800, hours=2)
        run(at_boundary - timedelta(seconds=1))
        assert google_calls == []
        [far] = plans
        assert far.is_noop

        run(at_boundary)
        assert google_calls == [(home, hotel)]
        assert backup_calls == []
        [near] = plans
        assert not (near.creates or near.deletes)
        [updated] = near.updates
        assert updated.event_id == "lodging_outbound"
        assert updated.prior_baseline_seconds == 1800
        assert updated.desired.baseline_seconds == 2700
        assert updated.desired.start == check_in - timedelta(seconds=2700)


# --- talk-prep Prep window seam (#381) ---------------------------------------


def _talk_events(*, with_prep: bool) -> list[dict]:
    talk = {
        "id": "qcontalk1",
        "summary": "QCon SF workshop",
        "location": "42 Example Ave",
        "start": {"dateTime": "2026-09-11T21:00:00Z"},
        "end": {"dateTime": "2026-09-11T23:00:00Z"},
    }
    prep = {
        "id": "prephold1",
        "summary": "Prep: QCon SF workshop",
        "start": {"dateTime": "2026-09-11T20:30:00Z"},
        "end": {"dateTime": "2026-09-11T21:00:00Z"},
    }
    return [prep, talk] if with_prep else [talk]


def _installed_mount(tmp_path: Path) -> Path:
    mount = tmp_path.resolve() / "skills"
    (mount / "tessl__talk-prep" / "scripts").mkdir(parents=True)
    (mount / "tessl__talk-prep" / "scripts" / "talk-prep.py").write_text("# provider stand-in\n")
    return mount


def _prep_sweep(monkeypatch, tmp_path, *, with_prep: bool, answer: object):
    """Run `_run_sweep` end to end over one talk; return (plan, reader argvs)."""
    from datetime import timedelta

    import prep_window

    real_meeting_blocks = reconcile_sweep.meeting_desired_blocks
    real_build_plan = reconcile_sweep.build_plan
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(
        _EmptyFetcher, "fetch_window", lambda self, **_: _talk_events(with_prep=with_prep)
    )
    monkeypatch.setattr(
        reconcile_sweep, "make_route", lambda _, **_kwargs: lambda o, d: timedelta(minutes=8)
    )
    monkeypatch.setattr(reconcile_sweep, "meeting_desired_blocks", real_meeting_blocks)
    monkeypatch.setattr(reconcile_sweep, "build_plan", real_build_plan)
    calls: list[list[str]] = []
    mount = _installed_mount(tmp_path)

    def run(argv):
        calls.append(argv)
        return answer

    monkeypatch.setattr(
        reconcile_sweep, "PrepWindows", lambda: prep_window.PrepWindows(run=run, mount=mount)
    )
    plans = []
    monkeypatch.setattr(
        reconcile_sweep,
        "finish_sweep",
        lambda plan, *_args, **_kwargs: plans.append(plan) or {"data": {}},
    )
    reconcile_sweep._run_sweep()
    return plans[0], calls, mount


def test_sweep_drives_a_talk_to_its_prep_hold_start(monkeypatch, tmp_path):
    hold = {
        "hold": {"id": "prephold1", "start": "2026-09-11T20:30:00Z", "end": "2026-09-11T21:00:00Z"}
    }
    plan, calls, mount = _prep_sweep(monkeypatch, tmp_path, with_prep=True, answer=hold)
    reader = mount / "tessl__talk-prep" / "scripts" / "talk-prep.py"
    assert calls == [[sys.executable, str(reader), "--prep-window", "qcontalk1"]]
    desired = {create.desired.kind: create.desired for create in plan.creates}
    outbound = desired["meeting_outbound"]
    assert outbound.end == outbound.anchor == datetime(2026, 9, 11, 20, 30, tzinfo=UTC)
    assert outbound.start == datetime(2026, 9, 11, 20, 22, tzinfo=UTC)
    assert outbound.prep_for == datetime(2026, 9, 11, 21, 0, tzinfo=UTC)
    # The return leg is untouched.
    assert desired["meeting_return"].start == datetime(2026, 9, 11, 23, 0, tzinfo=UTC)


def test_sweep_never_calls_the_reader_without_an_abutting_event(monkeypatch, tmp_path):
    plan, calls, _mount = _prep_sweep(monkeypatch, tmp_path, with_prep=False, answer=None)
    assert calls == []
    outbound = next(c.desired for c in plan.creates if c.desired.kind == "meeting_outbound")
    assert outbound.end == outbound.anchor == datetime(2026, 9, 11, 21, 0, tzinfo=UTC)
    assert outbound.prep_for is None


def test_sweep_hands_a_failed_read_to_the_planner_as_unavailable(monkeypatch, tmp_path):
    import prep_window

    captured = _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    monkeypatch.setattr(
        _EmptyFetcher, "fetch_window", lambda self, **_: _talk_events(with_prep=True)
    )
    mount = _installed_mount(tmp_path)

    def refuse(_argv):
        raise prep_window.PrepWindowUnavailable("talk-prep reader exited nonzero.")

    monkeypatch.setattr(
        reconcile_sweep, "PrepWindows", lambda: prep_window.PrepWindows(run=refuse, mount=mount)
    )
    reconcile_sweep._run_sweep()
    assert captured["prep_arrival"] == {}
    assert captured["prep_unavailable"] == frozenset({"qcontalk1"})


def test_sweep_hands_the_rate_limited_routes_to_finish_sweep(monkeypatch, tmp_path):
    _stub_live_clients(monkeypatch, lambda: None, tmp_path)
    seen = {}

    class LimitedMaps(reconcile_sweep._SweepMaps):
        def __init__(self, maps):
            super().__init__(maps)
            self.rate_limited_pairs.add(("A", "B"))

    monkeypatch.setattr(reconcile_sweep, "_SweepMaps", LimitedMaps)
    monkeypatch.setattr(
        reconcile_sweep,
        "finish_sweep",
        lambda *_args, **kwargs: seen.update(kwargs) or {"wake_agent": False, "data": {}},
    )
    reconcile_sweep._run_sweep()
    assert seen["rate_limited_pairs"] == {("A", "B")}
