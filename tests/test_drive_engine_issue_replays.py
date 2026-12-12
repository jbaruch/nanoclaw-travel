"""Anonymised position replays and timeline properties for #446."""

import random
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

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
            [(41, STAY, "Inn"), (44, STAY, "Next")],
            id="323",
        ),
        pytest.param(
            build([], [flight(18, 21), flight(46, 49, "BBB", "AAA")]),
            [(10, HOME, "House"), (25, HUB, "BBB"), (49, HOME, "House")],
            id="335-byair-only",
        ),
        pytest.param(
            build([room(15, 60)], [flight(17, 20)]),
            [(16, HOME, "House"), (20, STAY, "Inn")],
            id="335-early-stamp",
        ),
        pytest.param(
            build([room(15, 60)], [flight(17, 22)], (window(20, 23, 24),)),
            [(20, IN_TRANSIT, None), (23, STAY, "Inn")],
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
            [(45, STAY, "Inn"), (48, STAY, "Next")],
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
        assert timeline.at(t(hour)) == Place(kind, address)


def test_first_night_uses_paired_check_in_offset_even_if_in_flight():
    # 02:00 at UTC-5 is 07:00 UTC, in flight. Both UTC 02:00 and the
    # longest overlap would incorrectly assign the hotel to the origin.
    check_in = room(15, 16, offset=-5)
    check_in["summary"] = "Check-in: Inn"
    check_out = {**room(36, 37), "summary": "Check-out: Inn"}
    timeline = build([check_out, check_in], [flight(30, 33)])
    assert timeline.at(t(29)) == Place(HOME, "House")
    assert timeline.at(t(33)) == Place(STAY, "Inn")


@pytest.mark.parametrize("clock", [None, "unreadable", "2024-04-01T15:00"])
def test_missing_clock_uses_largest_overlap(clock):
    booking = room(15, 32)
    if clock is None:
        del booking["start_local"]
    else:
        booking["start_local"] = clock
    timeline = build([booking], [flight(25, 27)])
    assert timeline.at(t(24)) == Place(STAY, "Inn")
    assert timeline.at(t(27)) == Place(HUB, "BBB")


def test_kept_hotel_resumes_only_at_its_hub():
    timeline = build(
        [room(15, 90)], [flight(6, 9), flight(33, 36, "BBB", "CCC"), flight(58, 60, "CCC", "BBB")]
    )
    assert timeline.at(t(30)) == timeline.at(t(61)) == Place(STAY, "Inn")
    assert timeline.at(t(37)) == Place(HUB, "CCC")
    assert [s.kind for s in timeline.segments if isinstance(s, Ground)] == [
        HOME,
        STAY,
        PASS_THROUGH,
        STAY,
    ]


def test_presence_suppresses_neither_flight_nor_base_lookup():
    timeline = build(
        [room(15, 36)], [flight(5, 9), flight(44, 46, "BBB", "CCC")], (window(34, 40, 48),)
    )
    for hour in (35, 41):
        assert timeline.at(t(hour)) == Place(VENUE, "Hall")
        assert timeline.at(t(hour), presence=False) == Place(STAY, "Inn")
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
                bookings.append((72 * i + 15, 72 * (i + 1) + 10, dest))
        # Even at either extreme the first 02:00 falls between the same flights.
        booked = {hub for _, _, hub in bookings}
        for shift in (-12, 0, 12):
            rooms = [
                room(a + shift, b + rng.randint(-12, 12), f"Inn {hub}") for a, b, hub in bookings
            ]
            timeline = build(rooms, flights)
            grounds = [s for s in timeline.segments if isinstance(s, Ground)]
            assert len(grounds) == len(flights) + 1
            for i, ground in enumerate(grounds):
                start = flights[i - 1].arrives if i else None
                end = flights[i].departs if i < len(flights) else None
                assert (ground.start, ground.end) == (start, end)
                expected = [f"Inn {hubs[i]}"] if hubs[i] in booked else []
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
                            assert place == Place(STAY, expected[0])
                        elif hubs[i] == "AAA":
                            assert place == Place(HOME, "House")
                        else:
                            assert place == Place(HUB, hubs[i])
            assert [s.transport for s in timeline.segments if isinstance(s, Transit)] == flights
            for leg in flights:
                for instant in (leg.departs, leg.arrives - timedelta(microseconds=1)):
                    assert timeline.at(instant) == Place(IN_TRANSIT, None)


def test_generated_stamp_locality():
    """I5. Move each stamp independently within its segment, including both extremes."""
    rng = random.Random(242)

    def itinerary(times):
        a, b, c, d = times
        flights = [flight(2, 6), flight(210, 214, "BBB", "AAA")]
        return build([room(a, b), room(c, d, "Second")], flights)

    for _ in range(20):
        stamps = [
            24 + rng.randrange(6),
            62 + rng.randrange(6),
            96 + rng.randrange(6),
            136 + rng.randrange(6),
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
