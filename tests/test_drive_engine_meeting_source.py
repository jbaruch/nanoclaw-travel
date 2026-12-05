"""Tests for the meeting-leg source (scan results → unified DesiredBlocks).

Deterministic fixtures only — hand-built meeting/leg stand-ins (duck-typed to the
scan MeetingClass/TransitLeg surface), a fake router, fixed datetimes. These pin
the two behaviors that make meeting drives correct: an implausibly long routed
drive is suppressed (the operator is away), and each block carries the meeting's
local timezone. Unresolved anchors and route failures skip with diagnostics.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "skills" / "travel-core"))
sys.path.insert(0, str(REPO_ROOT / "skills" / "drive-engine"))

from block_codec import build_extended_properties, parse_block  # noqa: E402
from calendar_apply import build_create_args  # noqa: E402
from meeting_source import (  # noqa: E402
    TripPresence,
    booked_trips,
    exclude_drive_block_events,
    meeting_desired_blocks,
)
from reconcile import RouteAdmission  # noqa: E402

UTC = UTC


def _dt(h, mi=0, *, day=13):
    return datetime(2020, 7, day, h, mi, tzinfo=UTC)


@dataclass
class FakeLeg:
    direction: str
    origin: str | None
    destination: str | None
    arrive_by: datetime | None = None
    depart_after: datetime | None = None
    anchor_note: str | None = None
    gap_seconds: int | None = None


@dataclass
class FakeMeeting:
    meeting_id: str
    summary: str
    legs: tuple
    timezone: str | None = "America/Chicago"


def const_route(minutes):
    return lambda o, d: timedelta(minutes=minutes)


# --- outbound / return legs -------------------------------------------------


def test_outbound_leg_builds_arrive_by_anchored_block():
    m = FakeMeeting(
        "m1",
        "Swimming Practice",
        (FakeLeg("outbound", "Home", "Pool", arrive_by=_dt(9, 0)),),
    )
    blocks, skipped, _held = meeting_desired_blocks([m], route=const_route(27))
    assert skipped == []
    assert len(blocks) == 1
    b = blocks[0]
    assert b.kind == "meeting_outbound"
    assert b.identity == "m1"
    assert b.summary == "Drive: Swimming Practice"
    assert b.end == _dt(9, 0)  # arrive by meeting start
    assert b.start == _dt(9, 0) - timedelta(minutes=27)
    assert b.origin == "Home" and b.destination == "Pool"
    assert b.timezone == "America/Chicago"


def test_return_leg_builds_depart_after_anchored_block():
    m = FakeMeeting(
        "m1", "Swimming Practice", (FakeLeg("return", "Pool", "Home", depart_after=_dt(11, 0)),)
    )
    blocks, _, _held = meeting_desired_blocks([m], route=const_route(27))
    b = blocks[0]
    assert b.kind == "meeting_return"
    assert b.start == _dt(11, 0)
    assert b.end == _dt(11, 0) + timedelta(minutes=27)


def test_outbound_and_return_are_distinct_blocks():
    m = FakeMeeting(
        "m1",
        "Practice",
        (
            FakeLeg("outbound", "Home", "Pool", arrive_by=_dt(9)),
            FakeLeg("return", "Pool", "Home", depart_after=_dt(11)),
        ),
    )
    blocks, _, _held = meeting_desired_blocks([m], route=const_route(20))
    kinds = sorted(b.kind for b in blocks)
    assert kinds == ["meeting_outbound", "meeting_return"]


# --- travel-away suppression (the core fix) ---------------------------------


def test_a_drive_past_the_road_trip_bound_is_a_missing_booking():
    m = FakeMeeting(
        "m1", "Swimming Practice", (FakeLeg("outbound", "Home", "Pool TN", arrive_by=_dt(9)),)
    )
    blocks, skipped, held = meeting_desired_blocks([m], route=const_route(10 * 60))
    assert blocks == []
    assert any("no flight or train in TripIt" in s for s in skipped)
    assert [leg.identity for leg in held] == ["m1"]  # announced as unplanned


def test_a_booked_flight_or_train_replaces_a_long_drive():
    # A flight landing before the event, or a train leaving after it, is how he
    # gets there and back: no drive, and no hold keeping an assumed block.
    m = FakeMeeting(
        "m1",
        "Conference",
        (
            FakeLeg("outbound", "Home", "Venue", arrive_by=_dt(9)),
            FakeLeg("return", "Venue", "Home", depart_after=_dt(17)),
        ),
    )
    booked = [(_dt(5), _dt(7)), (_dt(19), _dt(22))]
    blocks, skipped, held = meeting_desired_blocks([m], route=const_route(5 * 60), booked=booked)
    assert blocks == [] and held == []
    assert sum("flight or train covers it" in s for s in skipped) == 2


def test_a_flight_outside_the_booking_window_does_not_count():
    m = FakeMeeting(
        "m1", "Pickup", (FakeLeg("outbound", "Home", "ATL", arrive_by=_dt(10, day=14)),)
    )
    booked = [(_dt(5, day=12), _dt(7, day=12))]  # two days earlier
    blocks, _skipped, _held = meeting_desired_blocks([m], route=const_route(4 * 60), booked=booked)
    assert [b.road_trip for b in blocks] == [True]


def test_booked_trips_reads_timed_flights_and_trains_only():
    schedule = [
        {"type": "Flight", "start": "2020-07-13T05:00:00Z", "end": "2020-07-13T07:00:00Z"},
        {"type": "Rail", "start": "2020-07-13T19:00:00Z", "end": "2020-07-13T22:00:00Z"},
        {"type": "Lodging", "start": "2020-07-13T15:00:00Z", "end": "2020-07-14T11:00:00Z"},
        {"type": "Flight", "start": "2020-07-13", "end": "2020-07-14"},
        {"type": "Flight", "start": "garbage", "end": None},
    ]
    assert booked_trips(schedule) == [(_dt(5), _dt(7)), (_dt(19), _dt(22))]
    assert booked_trips(None) == []


def test_plausible_drive_at_threshold_kept():
    m = FakeMeeting("m1", "Offsite", (FakeLeg("outbound", "Home", "Venue", arrive_by=_dt(9)),))
    blocks, _, _held = meeting_desired_blocks([m], route=const_route(180))  # exactly 3h
    assert [b.road_trip for b in blocks] == [False]  # an ordinary meeting drive


def test_bridge_drive_longer_than_gap_is_suppressed():
    # A bridge leg whose drive doesn't fit the gap between two meetings can't be
    # made — suppress it (the "5h drive in a 45-min gap" case), don't create it.
    m = FakeMeeting(
        "m1",
        "Second meeting",
        (FakeLeg("bridge", "Venue A", "Venue B", arrive_by=_dt(9), gap_seconds=45 * 60),),
    )
    blocks, skipped, _held = meeting_desired_blocks([m], route=const_route(90))  # 90min > 45min gap
    assert blocks == []
    assert any("exceeds the" in s and "gap" in s for s in skipped)


def test_booked_travel_suppresses_long_bridge_without_holding_it():
    m = FakeMeeting(
        "m1",
        "Second meeting",
        (FakeLeg("bridge", "Venue A", "Venue B", arrive_by=_dt(9), gap_seconds=10 * 60),),
    )
    booked = [(_dt(5), _dt(7))]
    blocks, skipped, held = meeting_desired_blocks([m], route=const_route(5 * 60), booked=booked)
    assert blocks == [] and held == []
    assert any("flight or train covers it" in note for note in skipped)


def test_bridge_drive_within_gap_is_kept():
    m = FakeMeeting(
        "m1",
        "Second meeting",
        (FakeLeg("bridge", "Venue A", "Venue B", arrive_by=_dt(9), gap_seconds=45 * 60),),
    )
    blocks, _, _held = meeting_desired_blocks([m], route=const_route(20))  # 20min < 45min gap
    assert len(blocks) == 1
    assert blocks[0].kind == "meeting_outbound"


# --- skip paths -------------------------------------------------------------


def test_unresolved_anchor_is_skipped():
    m = FakeMeeting(
        "m1",
        "Meeting",
        (FakeLeg("outbound", None, None, arrive_by=_dt(9), anchor_note="on trip, no lodging yet"),),
    )
    blocks, skipped, _held = meeting_desired_blocks([m], route=const_route(20))
    assert blocks == []
    assert any("no lodging" in s for s in skipped)


def test_route_failure_is_skipped():
    m = FakeMeeting("m1", "Meeting", (FakeLeg("outbound", "Home", "Venue", arrive_by=_dt(9)),))
    blocks, skipped, _held = meeting_desired_blocks([m], route=lambda o, d: None)
    assert blocks == []
    assert any("route failed" in s for s in skipped)


def test_meeting_with_no_legs_yields_nothing():
    m = FakeMeeting("m1", "Virtual standup", ())
    blocks, skipped, _held = meeting_desired_blocks([m], route=const_route(20))
    assert blocks == [] and skipped == []


# --- self-ingestion guard: drop the engine's own Drive: blocks from scan input ---


def test_exclude_drive_block_events_by_summary_prefix():
    events = [
        {"id": "e1", "summary": "Swimming Practice", "location": "Pool"},
        {"id": "d1", "summary": "Drive: Swimming Practice", "location": "Pool"},
        {"id": "e2", "summary": "Dentist"},
    ]
    kept = exclude_drive_block_events(events)
    assert [e["id"] for e in kept] == ["e1", "e2"]  # the Drive: block is dropped


def test_exclude_drive_block_events_by_marker():
    # A drive block recognized by its codec state is dropped even if some tool
    # renamed the summary — no self-referential re-ingestion.
    events = [
        {
            "id": "d1",
            "summary": "renamed somehow",
            "extendedProperties": build_extended_properties(
                identity="BNA-JFK-20200712T0900Z",
                kind="airport_departure",
                baseline_seconds=600,
                anchor=_dt(8, 0),
                origin="Home",
                destination="BNA",
            ),
        },
        {"id": "e1", "summary": "Real meeting"},
    ]
    kept = exclude_drive_block_events(events)
    assert [e["id"] for e in kept] == ["e1"]


def test_exclude_keeps_retired_drive_planner_blocks_for_scan_has_block():
    # A block the retired drive-planner left must PASS THROUGH: scan reads its
    # marker to bucket the meeting as already handled. Dropping it would make
    # the engine create a duplicate block on top of it.
    events = [
        {
            "id": "dp1",
            "summary": "Drive: Swimming Practice",
            "description": "x\n[drive-planner:meeting=mtg9:dir=outbound]\n",
        },
        {
            "id": "de1",
            "summary": "Drive: Football",
            "extendedProperties": build_extended_properties(
                identity="mtg8",
                kind="meeting_outbound",
                baseline_seconds=600,
                anchor=_dt(8, 0),
                origin="Home",
                destination="Venue",
            ),
        },
        {"id": "x1", "summary": "Drive: no marker at all"},
        {"id": "m1", "summary": "Real meeting"},
    ]
    assert [e["id"] for e in exclude_drive_block_events(events)] == ["dp1", "m1"]


# --- display zone (#301) ----------------------------------------------------


def test_display_tz_overrides_the_meeting_zone():
    """A source event with a stale `+02:00` offset on an `America/Chicago`
    event scans to `Etc/GMT-2`; the block must render on the operator's clock."""
    m = FakeMeeting(
        "m1",
        "Baruch 1:1",
        (FakeLeg("outbound", "Home", "1004 Nelson Merry St", arrive_by=_dt(19, 0)),),
        timezone="Etc/GMT-2",
    )
    blocks, skipped, _held = meeting_desired_blocks(
        [m], route=const_route(38), display_tz="America/Chicago"
    )
    assert skipped == []
    assert [b.timezone for b in blocks] == ["America/Chicago"]
    assert blocks[0].end == _dt(19, 0)  # the instant is untouched


def test_no_display_tz_keeps_the_meeting_zone():
    m = FakeMeeting(
        "m1",
        "Baruch 1:1",
        (FakeLeg("outbound", "Home", "1004 Nelson Merry St", arrive_by=_dt(19, 0)),),
        timezone="Etc/GMT-2",
    )
    blocks, _, _held = meeting_desired_blocks([m], route=const_route(38), display_tz=None)
    assert [b.timezone for b in blocks] == ["Etc/GMT-2"]
    assert [b.zone_from_operator for b in blocks] == [False]


def test_display_tz_marks_the_block_zone_as_the_operators():
    """#309: only an operator-supplied zone may re-patch an existing block."""
    m = FakeMeeting(
        "m1",
        "Baruch 1:1",
        (FakeLeg("outbound", "Home", "1004 Nelson Merry St", arrive_by=_dt(19, 0)),),
        timezone="Etc/GMT-2",
    )
    blocks, _, _held = meeting_desired_blocks(
        [m], route=const_route(38), display_tz="America/Chicago"
    )
    assert [b.zone_from_operator for b in blocks] == [True]


# --- a leg whose origin is its destination (#301) ---------------------------


def test_leg_from_the_anchor_to_the_anchor_is_skipped():
    """A home→home leg is a zero-length drive that still lands as a degenerate
    one-minute block. No block, one diagnostic."""
    m = FakeMeeting(
        "m1",
        "ExamOne Appointment",
        (FakeLeg("outbound", "Home", "Home", arrive_by=_dt(15, 0)),),
    )
    calls: list[tuple[str, str]] = []

    def route(o, d):
        calls.append((o, d))
        return timedelta(0)

    blocks, skipped, _held = meeting_desired_blocks([m], route=route)
    assert blocks == []
    assert skipped == ["meeting m1 outbound: origin is the destination — no drive"]
    assert calls == []  # never routed


# --- trips the operator drives to (#242) ------------------------------------


HOME_ADDR = "12 Example St, Sampleton"
LODGING = "611 Historic Nature Trail Gatlinburg"
VENUE = "Rocky Top Sports World"


def _pair_route(pairs):
    return lambda o, d: pairs.get((o, d))


def test_a_long_drive_with_no_booking_is_planned_as_a_road_trip():
    # 2026-11-07 Asher pickup at ATL: 227 min from home, no flight or train in
    # TripIt, and the drive was dropped without a word (#377).
    meeting = FakeMeeting(
        "m1", "Asher pickup", (FakeLeg("outbound", HOME_ADDR, VENUE, arrive_by=_dt(20)),)
    )
    blocks, skipped, held = meeting_desired_blocks([meeting], route=const_route(227))
    assert [(b.origin, b.road_trip) for b in blocks] == [(HOME_ADDR, True)]
    assert skipped == [] and held == []


def test_away_suppression_spared_for_a_trip_the_operator_drives_to():
    """The cap means "not positioned to drive it — they flew, or are elsewhere".
    On a confirmed drive trip that premise is false, and suppressing deleted the
    event the trip exists for."""
    meeting = FakeMeeting(
        "m1", "Opening Ceremony", (FakeLeg("outbound", HOME_ADDR, VENUE, arrive_by=_dt(20)),)
    )
    blocks, skipped, _held = meeting_desired_blocks(
        [meeting],
        route=const_route(234),
        driving_to={"m1": TripPresence(lodging=LODGING, is_first=True, is_last=False)},
    )
    assert [b.origin for b in blocks] == [HOME_ADDR]
    assert [b.destination for b in blocks] == [VENUE]
    assert skipped == []


def test_the_drive_back_from_a_mid_trip_event_goes_to_the_lodging_not_home():
    """`scan` resolves one anchor per meeting at the event's start, so a check-in
    stamped after the first event made that event's return leg drive home — out
    of the middle of a trip."""
    meeting = FakeMeeting(
        "m1", "Opening Ceremony", (FakeLeg("return", VENUE, HOME_ADDR, depart_after=_dt(22)),)
    )
    routes = _pair_route(
        {(VENUE, LODGING): timedelta(minutes=13), (VENUE, HOME_ADDR): timedelta(minutes=234)}
    )
    blocks, _skipped, _held = meeting_desired_blocks(
        [meeting],
        route=routes,
        driving_to={"m1": TripPresence(lodging=LODGING, is_first=True, is_last=False)},
    )
    assert [(b.origin, b.destination) for b in blocks] == [(VENUE, LODGING)]
    assert blocks[0].end - blocks[0].start == timedelta(minutes=13)


def test_the_drive_back_from_the_last_event_keeps_home():
    """`lodging_source` owns the drive home; this leg deferring to it keeps one
    owner for the way back."""
    meeting = FakeMeeting(
        "m1", "Final game", (FakeLeg("return", VENUE, HOME_ADDR, depart_after=_dt(22)),)
    )
    routes = _pair_route(
        {(VENUE, LODGING): timedelta(minutes=13), (VENUE, HOME_ADDR): timedelta(minutes=234)}
    )
    blocks, _skipped, _held = meeting_desired_blocks(
        [meeting],
        route=routes,
        driving_to={"m1": TripPresence(lodging=LODGING, is_first=False, is_last=True)},
    )
    assert [(b.origin, b.destination) for b in blocks] == [(VENUE, HOME_ADDR)]


def test_the_drive_out_to_a_later_event_starts_from_the_lodging():
    meeting = FakeMeeting("m2", "Game", (FakeLeg("outbound", HOME_ADDR, VENUE, arrive_by=_dt(18)),))
    routes = _pair_route(
        {(LODGING, VENUE): timedelta(minutes=13), (HOME_ADDR, VENUE): timedelta(minutes=234)}
    )
    blocks, _skipped, _held = meeting_desired_blocks(
        [meeting],
        route=routes,
        driving_to={"m2": TripPresence(lodging=LODGING, is_first=False, is_last=True)},
    )
    assert [(b.origin, b.destination) for b in blocks] == [(LODGING, VENUE)]


def test_a_venue_at_the_lodging_collapses_after_the_presence_rewrite():
    """Mid-trip, the outbound origin is rewritten home→lodging; a meeting held
    AT the lodging then reads lodging→lodging and is skipped, not routed."""
    meeting = FakeMeeting(
        "m2", "Hotel breakfast talk", (FakeLeg("outbound", HOME_ADDR, LODGING, arrive_by=_dt(8)),)
    )
    blocks, skipped, _held = meeting_desired_blocks(
        [meeting],
        route=const_route(5),
        driving_to={"m2": TripPresence(lodging=LODGING, is_first=False, is_last=False)},
    )
    assert blocks == []
    assert skipped == ["meeting m2 outbound: origin is the destination — no drive"]


def test_a_venue_at_the_lodging_collapses_despite_formatting_differences():
    """Copilot on #308: the schedule's lodging is only stripped while the
    scan's location is whitespace-collapsed; a line break or a case change
    between the two must still read as the same place."""
    lodging = "Grand Hotel,\n  1 Main St, Sampleton"
    meeting = FakeMeeting(
        "m3",
        "Hotel breakfast talk",
        (FakeLeg("outbound", HOME_ADDR, "grand hotel, 1 main st, sampleton", arrive_by=_dt(8)),),
    )
    blocks, skipped, _held = meeting_desired_blocks(
        [meeting],
        route=const_route(5),
        driving_to={"m3": TripPresence(lodging=lodging, is_first=False, is_last=False)},
    )
    assert blocks == []
    assert skipped == ["meeting m3 outbound: origin is the destination — no drive"]


def test_the_drive_out_to_the_first_event_keeps_home():
    """They really do set off from the house."""
    meeting = FakeMeeting(
        "m1", "Opening Ceremony", (FakeLeg("outbound", HOME_ADDR, VENUE, arrive_by=_dt(20)),)
    )
    routes = _pair_route(
        {(LODGING, VENUE): timedelta(minutes=13), (HOME_ADDR, VENUE): timedelta(minutes=234)}
    )
    blocks, _skipped, _held = meeting_desired_blocks(
        [meeting],
        route=routes,
        driving_to={"m1": TripPresence(lodging=LODGING, is_first=True, is_last=False)},
    )
    assert [(b.origin, b.destination) for b in blocks] == [(HOME_ADDR, VENUE)]


def test_a_bridge_leg_keeps_its_prior_venue_origin_on_a_driving_trip():
    """A bridge leg runs venue→venue between two tight-gap meetings; its origin
    is the prior venue, not the anchor. Rewriting it to the lodging invents a
    detour through the hotel between back-to-back events."""
    meeting = FakeMeeting(
        "m2",
        "Second session",
        (FakeLeg("bridge", "Prior Venue", VENUE, arrive_by=_dt(15), gap_seconds=3600),),
    )
    routes = _pair_route(
        {("Prior Venue", VENUE): timedelta(minutes=20), (LODGING, VENUE): timedelta(minutes=13)}
    )
    blocks, _skipped, _held = meeting_desired_blocks(
        [meeting],
        route=routes,
        driving_to={"m2": TripPresence(lodging=LODGING, is_first=False, is_last=False)},
    )
    assert [(b.origin, b.destination) for b in blocks] == [("Prior Venue", VENUE)]


# --- talk-prep Prep arrival target (#381) ------------------------------------
#
# The 11-19 QCon talk: 13:00 PST (21:00Z), Prep hold 12:30 PST (20:30Z), an
# 8-minute route from the hotel.

QCON_TALK = datetime(2026, 11, 19, 21, 0, tzinfo=UTC)
QCON_PREP = datetime(2026, 11, 19, 20, 30, tzinfo=UTC)


def _qcon(*, talk=QCON_TALK):
    return FakeMeeting(
        "qcon",
        "QCon SF workshop",
        (
            FakeLeg("outbound", "Hotel", "Hyatt Regency SF", arrive_by=talk),
            FakeLeg("return", "Hyatt Regency SF", "Hotel", depart_after=talk + timedelta(hours=2)),
        ),
        timezone="America/Los_Angeles",
    )


def _by_kind(blocks):
    return {b.kind: b for b in blocks}


def test_a_talk_drive_arrives_at_the_prep_start():
    blocks, skipped, held = meeting_desired_blocks(
        [_qcon()], route=const_route(8), prep_arrival={"qcon": QCON_PREP}
    )
    assert skipped == [] and held == []
    outbound = _by_kind(blocks)["meeting_outbound"]
    assert outbound.end == outbound.anchor == QCON_PREP
    assert outbound.start == datetime(2026, 11, 19, 20, 22, tzinfo=UTC)
    assert outbound.prep_for == QCON_TALK
    assert outbound.earliest_start is None
    returning = _by_kind(blocks)["meeting_return"]
    assert returning.start == returning.anchor == QCON_TALK + timedelta(hours=2)
    assert returning.prep_for is None


def test_a_moved_talk_drive_follows_the_moved_prep_hold():
    moved_talk = QCON_TALK + timedelta(days=1, hours=1)
    blocks, _, _ = meeting_desired_blocks(
        [_qcon(talk=moved_talk)],
        route=const_route(8),
        prep_arrival={"qcon": moved_talk - timedelta(minutes=30)},
    )
    outbound = _by_kind(blocks)["meeting_outbound"]
    assert outbound.anchor == moved_talk - timedelta(minutes=30)
    assert outbound.prep_for == moved_talk


def test_a_talk_without_a_prep_hold_keeps_the_talk_start():
    # A removed hold (the reader said null) and a talk with no hold read the same.
    with_none, _, _ = meeting_desired_blocks([_qcon()], route=const_route(8), prep_arrival={})
    today, _, _ = meeting_desired_blocks([_qcon()], route=const_route(8))
    assert with_none == today
    outbound = _by_kind(today)["meeting_outbound"]
    assert outbound.end == outbound.anchor == QCON_TALK
    assert outbound.prep_for is None


def test_a_prep_target_for_another_meeting_changes_nothing():
    blocks, _, _ = meeting_desired_blocks(
        [_qcon()], route=const_route(8), prep_arrival={"other": QCON_PREP}
    )
    assert _by_kind(blocks)["meeting_outbound"].anchor == QCON_TALK


def test_an_unavailable_prep_read_holds_the_arriving_leg_only():
    blocks, skipped, held = meeting_desired_blocks(
        [_qcon()], route=const_route(8), prep_unavailable=frozenset({"qcon"})
    )
    assert [b.kind for b in blocks] == ["meeting_return"]
    assert [(h.identity, h.kind, h.when) for h in held] == [("qcon", "meeting_outbound", QCON_TALK)]
    assert skipped == ["meeting qcon outbound: talk-prep Prep window unavailable"]


def test_a_held_prep_read_keeps_the_existing_block_through_reconcile():
    from block_codec import GEN_UNIFIED, ParsedBlock
    from reconcile import plan_reconcile

    blocks, _, held = meeting_desired_blocks(
        [_qcon()], route=const_route(8), prep_unavailable=frozenset({"qcon"})
    )
    current = ParsedBlock(
        generation=GEN_UNIFIED,
        event_id="qcon-block",
        identity="qcon",
        kind="meeting_outbound",
        anchor=QCON_PREP,
        origin="Hotel",
        destination="Hyatt Regency SF",
        baseline_seconds=480,
    )
    plan = plan_reconcile(
        [b for b in blocks if b.kind == "meeting_outbound"],
        [current],
        held=frozenset(h.key for h in held),
        now=QCON_PREP - timedelta(days=7),
    )
    assert plan.is_noop


def _bridged(minutes_gap):
    return FakeMeeting(
        "qcon",
        "QCon SF workshop",
        (
            FakeLeg(
                "bridge",
                "Moscone West",
                "Hyatt Regency SF",
                arrive_by=QCON_TALK,
                gap_seconds=minutes_gap * 60,
            ),
        ),
    )


def test_a_bridge_drive_that_fits_before_prep_arrives_at_the_prep_start():
    # The previous meeting ends 12:00 PST; 20 min drive; Prep at 12:30.
    blocks, skipped, held = meeting_desired_blocks(
        [_bridged(60)], route=const_route(20), prep_arrival={"qcon": QCON_PREP}
    )
    assert skipped == [] and held == []
    (bridge,) = blocks
    assert bridge.end == bridge.anchor == QCON_PREP
    assert bridge.start == QCON_PREP - timedelta(minutes=20)
    assert bridge.prep_for == QCON_TALK
    assert bridge.earliest_start == QCON_TALK - timedelta(minutes=60)  # previous meeting's end


def test_a_bridge_drive_that_cannot_reach_prep_keeps_the_talk_start():
    # Q1 (a): the previous meeting ends 12:15 PST; a 20 min drive reaches the
    # 13:00 talk but not the 12:30 Prep, so it is still planned to the talk.
    blocks, skipped, held = meeting_desired_blocks(
        [_bridged(45)], route=const_route(20), prep_arrival={"qcon": QCON_PREP}
    )
    assert held == []
    (bridge,) = blocks
    assert bridge.end == bridge.anchor == QCON_TALK
    assert bridge.prep_for is None
    assert bridge.earliest_start == QCON_TALK - timedelta(minutes=45)
    assert skipped == [
        "meeting qcon bridge: 20min drive from the previous meeting can't reach the "
        "talk-prep Prep start — arriving by the talk start"
    ]


def test_a_bridge_drive_that_exactly_fits_before_prep_retargets():
    blocks, skipped, _ = meeting_desired_blocks(
        [_bridged(50)], route=const_route(20), prep_arrival={"qcon": QCON_PREP}
    )
    assert skipped == []
    assert blocks[0].anchor == QCON_PREP
    assert blocks[0].start == QCON_TALK - timedelta(minutes=50)


def test_repeat_bridge_uses_fresh_fit_even_when_the_prior_prep_target_matches():
    meetings = [_bridged(50)]
    prep = {"qcon": QCON_PREP}
    (first,), _, _ = meeting_desired_blocks(meetings, route=const_route(20), prep_arrival=prep)
    assert first.anchor == QCON_PREP
    current = parse_block({"id": "bridge", **build_create_args(first, calendar_id="primary")})
    assert current is not None

    (repeat,), skipped, held = meeting_desired_blocks(
        meetings,
        route=const_route(25),
        prep_arrival=prep,
        admission=RouteAdmission([current], now=QCON_PREP - timedelta(days=1)),
    )
    assert repeat.anchor == QCON_TALK
    assert repeat.start == QCON_TALK - timedelta(minutes=25)
    assert skipped and not held
