"""Anonymised position replays and timeline properties for #446."""

import random
import sys
from datetime import UTC, datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "travel-core"))

# The shared bundle resolves after the path insert.
from itinerary import (  # noqa: E402
    HOME,
    HUB,
    IN_TRANSIT,
    PASS_THROUGH,
    STAY,
    VENUE,
    AmbiguousTransport,
    AttendancePresence,
    AttendanceScope,
    Ground,
    Place,
    Timeline,
    Transit,
    Transport,
)


def t(hour: float) -> datetime:
    return datetime(2024, 4, 1, tzinfo=UTC) + timedelta(hours=hour)


def flight(start, end, origin="AAA", destination="BBB"):
    return Transport(t(start), t(end), origin, destination)


def room(start, end, address="Inn", offset=0):
    return {
        "type": "Lodging",
        "summary": address,
        "location": address,
        "start": t(start).isoformat(),
        "end": t(end).isoformat(),
        "start_local": t(start).astimezone(timezone(timedelta(hours=offset))).isoformat(),
    }


def window(start, end, day_end):
    return AttendancePresence("expo", t(start), t(end), t(day_end), "Hall")


def trip():
    return {"type": "Trip", "location": "Centroid", "start": "2024-04-01", "end": "2024-04-30"}


def build(rooms=(), flights=(), attendance=()):
    return Timeline(
        [trip(), *rooms],
        home_address="House",
        home_airports=frozenset({"aaa"}),
        transports=flights,
        hub_zones=dict.fromkeys(("AAA", "BBB", "CCC", "DDD", "EEE"), ZoneInfo("UTC")),
        attendances=attendance,
        attendance_scopes=tuple(
            AttendanceScope(w.identity, w.start, w.day_end) for w in attendance
        ),
    )


@pytest.mark.parametrize(
    "timeline, probes",
    [
        pytest.param(
            build([room(0, 10, "Coast"), room(15, 35, "Airport inn")], [flight(31, 33)]),
            [(8, STAY, "Coast"), (29, STAY, "Airport inn"), (33, HUB, "BBB")],
            id="154",
        ),
        pytest.param(build([room(22, 60)]), [(19, STAY, "Inn"), (23, STAY, "Inn")], id="242"),
        pytest.param(build(), [(12, HOME, "House")], id="314"),
        pytest.param(
            build(
                [room(12, 33), room(37, 60, "Next")], [flight(5, 8), flight(42, 44, "BBB", "CCC")]
            ),
            [(36, STAY, "Inn"), (41, STAY, "Next"), (44, HUB, "CCC")],
            id="323",
        ),
        pytest.param(
            build([], [flight(18, 21), flight(46, 49, "BBB", "AAA")]),
            [(10, HOME, "House"), (25, HUB, "BBB"), (49, HOME, "House")],
            id="335-byair-only",
        ),
        pytest.param(
            build([room(15, 60)], [flight(17, 20)]),
            [(16, STAY, "Inn"), (20, HUB, "BBB")],
            id="335-early-stamp",
        ),
        pytest.param(
            build([room(15, 60)], [flight(17, 22)], (window(20, 23, 24),)),
            [(20, IN_TRANSIT, None), (22, VENUE, "Hall"), (22.5, VENUE, "Hall"), (23, HUB, "BBB")],
            id="350",
        ),
        pytest.param(
            build([], [flight(5, 8), flight(57, 60, "BBB", "AAA")], (window(35, 42, 48),)),
            [(34, HUB, "BBB"), (38, VENUE, "Hall")],
            id="356",
        ),
        pytest.param(
            build([room(15, 36)], [flight(6, 9)], (window(35, 42, 48),)),
            [(35, VENUE, "Hall"), (39, VENUE, "Hall"), (43, VENUE, "Hall"), (48, STAY, "Inn")],
            id="373",
        ),
        pytest.param(
            build([], [flight(18, 20, "BBB", "AAA"), flight(29, 32)]),
            [(20, HOME, "House"), (28, HOME, "House")],
            id="400",
        ),
        pytest.param(
            build(
                [],
                [flight(6, 10), flight(22, 27, "BBB", "CCC"), flight(29, 30, "CCC", "AAA")],
                (window(17, 20, 24),),
            ),
            [(10, HUB, "BBB"), (18, VENUE, "Hall"), (28, HUB, "CCC")],
            id="402",
        ),
        pytest.param(
            build([room(15, 60)], [flight(-2, 9)]), [(9, STAY, "Inn"), (10, STAY, "Inn")], id="407"
        ),
        pytest.param(
            build(
                [room(15, 154, "Old"), room(183, 210, "New")],
                [
                    flight(5, 8),
                    flight(156, 158, "BBB", "CCC"),
                    flight(160, 166, "CCC", "DDD"),
                    flight(168.5, 178, "DDD", "EEE"),
                ],
            ),
            [
                (155, STAY, "Old"),
                (159, HUB, "CCC"),
                (168, HUB, "DDD"),
                (178, STAY, "New"),
                (182, STAY, "New"),
            ],
            id="445-forward",
        ),
        pytest.param(
            build(
                [room(15, 34), room(36, 55, "Next")],
                [flight(6, 9), flight(46, 47.75, "BBB", "CCC")],
            ),
            [(35, STAY, "Inn"), (45, STAY, "Next"), (48, HUB, "CCC")],
            id="445-reverse",
        ),
        pytest.param(
            build(
                [room(15, 35)],
                [flight(6, 9), flight(37, 41, "BBB", "CCC"), flight(43, 46, "CCC", "AAA")],
            ),
            [(42, HUB, "CCC"), (46, HOME, "House")],
            id="445-home-hotel",
        ),
        pytest.param(
            build(
                [room(15, 59, "Rental")],
                [
                    flight(6, 9),
                    flight(62, 71, "BBB", "DDD"),
                    flight(74, 78, "DDD", "EEE"),
                    flight(80, 82, "EEE", "AAA"),
                ],
            ),
            [(73, HUB, "DDD"), (79, HUB, "EEE"), (82, HOME, "House")],
            id="445-home-rental",
        ),
        pytest.param(
            build([], [flight(5, 8), flight(40, 42, "CCC", "DDD")]),
            [(39, HUB, "BBB")],
            id="different-hub-transfer",
        ),
        pytest.param(
            build([room(15, 35), room(40, 60, "Next")]),
            [(39, STAY, "Inn"), (40, STAY, "Next")],
            id="road-trip-gap",
        ),
        pytest.param(
            build(
                [room(15, 60), room(34, 39, "Day")], [flight(6, 9), flight(44, 46, "BBB", "AAA")]
            ),
            [(33, STAY, "Inn"), (34, STAY, "Day"), (39, STAY, "Inn")],
            id="day-use",
        ),
    ],
)
def test_positions(timeline, probes):
    for hour, kind, address in probes:
        place = timeline.at(t(hour))
        assert (place.kind, place.address) == (kind, address)


def test_paired_stay_uses_check_in_even_when_first_night_is_in_flight():
    check_in = room(15, 16, offset=-5)
    check_in["summary"] = "Check-in: Inn"
    check_out = {**room(36, 37), "summary": "Check-out: Inn"}
    timeline = build([check_out, check_in], [flight(30, 33)])
    assert timeline.at(t(29)) == Place(STAY, "Inn", lodging_state="occupied")
    assert timeline.at(t(33)) == Place(HUB, "BBB")


@pytest.mark.parametrize("clock", [None, "unreadable", "2024-04-01T15:00"])
def test_missing_clock_uses_check_in(clock):
    booking = room(15, 32)
    if clock is None:
        del booking["start_local"]
    else:
        booking["start_local"] = clock
    timeline = build([booking], [flight(25, 27)])
    assert timeline.at(t(24)) == Place(STAY, "Inn", lodging_state="occupied")
    assert timeline.at(t(27)) == Place(HUB, "BBB")


def test_stay_belongs_only_to_its_check_in_segment():
    timeline = build(
        [room(15, 90)], [flight(6, 9), flight(33, 36, "BBB", "CCC"), flight(58, 60, "CCC", "BBB")]
    )
    assert timeline.at(t(30)) == Place(STAY, "Inn", lodging_state="occupied")
    assert timeline.at(t(61)) == Place(HUB, "BBB")
    assert timeline.at(t(37)) == Place(HUB, "CCC")
    assert [s.kind for s in timeline.segments if isinstance(s, Ground)] == [
        HOME,
        STAY,
        PASS_THROUGH,
        PASS_THROUGH,
    ]


def test_presence_suppresses_neither_flight_nor_base_lookup():
    timeline = build(
        [room(15, 36)], [flight(5, 9), flight(44, 46, "BBB", "CCC")], (window(34, 40, 48),)
    )
    for hour in (35, 41):
        assert timeline.at(t(hour)) == Place(VENUE, "Hall", "expo")
        state = "occupied" if hour == 35 else "released"
        assert timeline.at(t(hour), presence=False) == Place(STAY, "Inn", lodging_state=state)
    assert timeline.at(t(44)) == Place(IN_TRANSIT, None)
    assert timeline.at(t(46)) == Place(HUB, "CCC")


def test_schedule_flights_prefer_live_times_and_ignore_rail():
    schedule = [
        {
            "type": "Flight",
            "start": t(6).isoformat(),
            "end": t(8).isoformat(),
            "summary": "AAA to BBB",
        },
        {"type": "Rail", "start": t(12).isoformat(), "end": t(14).isoformat()},
    ]
    live = Transport(t(7), t(9), scheduled=t(6))
    timeline = Timeline(schedule, home_address=None, transports=[live])
    assert timeline.at(t(6)) == Place(HOME, None)
    assert timeline.at(t(8)) == Place(IN_TRANSIT, None)
    assert timeline.at(t(13)) == Place(HUB, "BBB")
    with pytest.raises(AmbiguousTransport, match="no route"):
        Timeline(schedule, home_address=None, transports=[Transport(t(7), t(9))])


def test_reject_naive_query_and_overlapping_attendance():
    with pytest.raises(ValueError, match="timezone-aware"):
        build().at(datetime(2024, 4, 1))
    with pytest.raises(ValueError, match="overlapping"):
        build(attendance=(window(10, 13, 24), window(12, 15, 24)))


def test_generated_segment_invariants():
    """I1–I4. Check against known flight boundaries even if a stamp crosses one."""
    rng = random.Random(446)
    for _ in range(50):
        flights = []
        bookings = []
        hubs = ["AAA", "BBB", "CCC", "DDD", "AAA"]
        for i, (origin, dest) in enumerate(zip(hubs, hubs[1:], strict=False)):
            depart = 72 * i + rng.randint(6, 14)
            flights.append(flight(depart, depart + rng.randint(1, 6), origin, dest))
            if i < 3 and rng.choice([True, False]):
                bookings.append((72 * i + rng.randint(6, 25), 72 * (i + 1) + 10, dest))
        for shift in (-12, 0, 12):
            rooms = [
                room(a + shift, b + rng.randint(-12, 12), f"Inn {hub}") for a, b, hub in bookings
            ]
            # Count crossed departures independently of clamping.
            owners = {}
            for a, _, hub in bookings:
                owners[f"Inn {hub}"] = sum(f.departs <= t(a + shift) for f in flights)
            timeline = build(rooms, flights)
            grounds = [s for s in timeline.segments if isinstance(s, Ground)]
            assert len(grounds) == len(flights) + 1
            for i, ground in enumerate(grounds):
                start = flights[i - 1].arrives if i else None
                end = flights[i].departs if i < len(flights) else None
                assert (ground.start, ground.end) == (start, end)
                expected = [hotel for hotel, owner in owners.items() if owner == i]
                assert [stay.address for stay in ground.stays] == expected
                for stay in ground.stays:
                    assert start is None or start <= stay.start < stay.end
                    assert end is None or stay.start < stay.end <= end
                for hour in range(0, 260, 3):
                    instant = t(hour)
                    if (start is None or start <= instant) and (end is None or instant < end):
                        place = timeline.at(instant)
                        assert place.address != "Centroid"
                        if expected:
                            assert place.kind == STAY and place.address in expected
                        elif hubs[i] == "AAA":
                            assert place == Place(HOME, "House")
                        else:
                            assert place == Place(HUB, hubs[i])
            assert [s.transport for s in timeline.segments if isinstance(s, Transit)] == flights
            for leg in flights:
                for instant in (leg.departs, leg.arrives - timedelta(microseconds=1)):
                    assert timeline.at(instant) == Place(IN_TRANSIT, None)


@pytest.mark.parametrize(
    "second_start, probe, expected",
    [
        pytest.param(10, 9, Place(STAY, "A", lodging_state="upcoming"), id="upcoming-tie"),
        pytest.param(15, 45, Place(STAY, "B", lodging_state="released"), id="released"),
    ],
)
def test_overlapping_overnight_checkout_does_not_change_anchor(second_start, probe, expected):
    for checkout in (30, 36):
        rooms = [
            dict(room(10, checkout, "A"), uid="booking-a"),
            dict(room(second_start, 35, "B"), uid="booking-b"),
        ]
        for order in permutations(rooms):
            assert build(order, [flight(5, 8)]).at(t(probe)) == expected


def test_overlapping_overnight_precedence_uses_booked_check_in_and_uid():
    # Arrival clamps both occupancy starts to the same instant.
    a = dict(room(9, 40, "A"), uid="booking-z")
    b = dict(room(10, 41, "B"), uid="booking-a")
    for order in permutations([a, b]):
        assert build(order, [flight(5, 12)]).at(t(12)).address == "B"

    a = dict(room(10, 40, "A"), uid="booking-z")
    for order in permutations([a, b]):
        timeline = build(order, [flight(5, 8)])
        assert timeline.at(t(9)).address == "B"
        assert timeline.at(t(10)).address == "A"
        assert timeline.at(t(45)).address == "A"


def test_generated_stamp_locality():
    """I5. Move each stamp independently within its segment, including both extremes."""
    rng = random.Random(242)

    def itinerary(times):
        a, b, c, d = times
        flights = [flight(2, 6), flight(210, 214, "BBB", "AAA")]
        return build([room(a, b), room(c, d, "Second")], flights)

    for _ in range(20):
        # Preserve check-in order and the overnight class while allowing overlap.
        stamps = [
            24 + rng.randrange(6),
            61 + rng.randrange(30),
            48 + rng.randrange(6),
            85 + rng.randrange(30),
        ]

        baseline = itinerary(stamps)
        for index, stamp in enumerate(stamps):
            for shift in (-12, rng.randint(-12, 12), 12):
                moved = stamps.copy()
                moved[index] += shift
                changed = itinerary(moved)
                for hour in range(216):
                    if not min(stamp, moved[index]) <= hour < max(stamp, moved[index]):
                        assert changed.at(t(hour)) == baseline.at(t(hour))


@pytest.mark.parametrize("missing_clock", [False, True])
@pytest.mark.parametrize(
    "arrival, day, overnight, probe",
    [
        ((4, 8), (10, 18), (15, 36), 16),
        ((8, 12), (10, 16), (9, 60), 13),
    ],
)
def test_day_use_wins_in_every_order(arrival, day, overnight, probe, missing_clock):
    rooms = [room(day[0], day[1], "Day"), room(overnight[0], overnight[1], "Hotel")]
    if missing_clock:
        del rooms[0]["start_local"]
    for order in permutations(rooms):
        timeline = build(order, [flight(*arrival)])
        assert timeline.at(t(probe)).address == "Day"
        assert timeline.at(t(day[1])).address == "Hotel"


@pytest.mark.parametrize("zone_source", ["booking", "hub", "unresolved", "invalid"])
def test_first_night_new_york_fall_back(zone_source, caplog):
    booking = dict(
        type="Lodging",
        start="2024-11-02T19:00Z",
        start_local="2024-11-02T15:00-04:00",
        end="2024-11-03T16:00Z",
        location="Hotel",
    )
    departure = datetime.fromisoformat("2024-11-03T06:30Z")
    arrival = datetime.fromisoformat("2024-11-03T09:00Z")
    # The check-in anchors the hotel to New York before the departure.
    route = ("JFK", "AAA") if zone_source == "hub" else ("AAA", "JFK")
    leg = Transport(departure, arrival, *route)
    if zone_source == "booking":
        booking["timezone"] = "America/New_York"
    if zone_source == "invalid":
        booking["timezone"] = "Invalid/Zone"
    zones = {"JFK": ZoneInfo("America/New_York")} if zone_source == "hub" else {}
    timeline = Timeline([booking], home_address=None, transports=[leg], hub_zones=zones)
    unresolved = zone_source in {"unresolved", "invalid"}
    expected_night = datetime(2024, 11, 3, 6 if unresolved else 7, tzinfo=UTC)
    ground = timeline.segments[0]
    assert isinstance(ground, Ground)
    assert ground.stays[0].first_night == expected_night
    assert timeline.at(departure - timedelta(seconds=1)) == Place(
        STAY, "Hotel", lodging_state="occupied", zone_unresolved=unresolved
    )
    assert timeline.at(arrival) == Place(HUB, route[1])
    assert sum("zone_unresolved" in record.message for record in caplog.records) == unresolved


def test_transport_spanning_day_room_keeps_check_in_segment_when_checkout_moves():
    leg = flight(18, 20)
    early, late = (build([room(15, end, "Day")], [leg]) for end in (22, 25))
    for hour, kind, address in [(10, STAY, "Day"), (18, IN_TRANSIT, None), (30, HUB, "BBB")]:
        assert early.at(t(hour)) == late.at(t(hour))
        assert (early.at(t(hour)).kind, early.at(t(hour)).address) == (kind, address)


@pytest.mark.parametrize("duration, expected", [(19.99, "Day"), (20, "Hotel"), (20.01, "Hotel")])
def test_day_use_threshold_uses_unclamped_utc_duration(duration, expected):
    timeline = build(
        [room(10, 10 + duration, "Day"), room(15, 50, "Hotel")],
        [flight(5, 8), flight(21, 23, "BBB", "CCC")],
    )
    assert timeline.at(t(16)).address == expected


def test_i5_return_available_at_attendance_end():
    early, late = (
        build([room(15, end)], [flight(5, 9)], (window(34, 40, 48),)) for end in (39, 41)
    )
    assert early.at(t(43)).address == "Hall"
    assert late.at(t(43)).address == "Inn"
    assert early.at(t(48)) == late.at(t(48))
    assert early.at(t(43), presence=False) == late.at(t(43), presence=False)


def test_lodging_availability_and_landing_identity():
    timeline = build([room(24, 54)], [flight(17, 22)], (window(20, 23, 24),))
    assert timeline.at(t(22.5)) == Place(VENUE, "Hall", "expo")
    assert timeline.at(t(22.5), presence=False) == Place(STAY, "Inn", lodging_state="upcoming")
    assert timeline.at(t(24)).lodging_state == "occupied"
    assert timeline.at(t(54)).lodging_state == "released"


def test_generated_check_in_assignment_and_venue_carry():
    # Assignment follows check-in across departures. Checkout by attendance
    # end can extend venue carry, per #373.
    rng = random.Random(446242)
    legs = [flight(5, 9), flight(34, 36, "BBB", "CCC")]
    for _ in range(40):
        start = rng.randint(9, 33)
        end = rng.randint(28, 52)
        for shift in (-12, rng.randint(-12, 12), 12):
            moved = start + shift
            original, changed = (build([room(a, 55)], legs) for a in (start, moved))
            for hour in range(60):
                if 5 <= hour < 9 or 34 <= hour < 36:
                    assert original.at(t(hour)) == changed.at(t(hour)) == Place(IN_TRANSIT, None)
                    continue
                for check_in, timeline in ((start, original), (moved, changed)):
                    owner = sum(leg.departs <= t(check_in) for leg in legs)
                    segment = 0 if hour < 5 else 1 if hour < 34 else 2
                    expected = "Inn" if segment == owner else ("House", "BBB", "CCC")[segment]
                    assert timeline.at(t(hour)).address == expected

            moved_end = end + shift
            original, changed = (
                build([room(15, b)], legs[:1], (window(34, 40, 48),)) for b in (end, moved_end)
            )
            for hour in range(9, 66):
                if min(end, moved_end) <= hour < max(end, moved_end):
                    continue
                before, after = original.at(t(hour)), changed.at(t(hour))
                if 40 <= hour < 48 and (end <= 40) != (moved_end <= 40):
                    assert before.kind == (VENUE if end <= 40 else STAY)
                    assert after.kind == (VENUE if moved_end <= 40 else STAY)
                else:
                    assert before == after
