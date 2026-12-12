"""The operator's itinerary as one timeline: where he is at any instant (#335).

Every drive leg is anchored at a position: the airport legs at the position
just before a flight or just after it, the meeting legs at the position around
the meeting. This module is the one place that position comes from.

The timeline is built from what moves him and where he sleeps:

- **Transports** (flights and trains) split time into ground periods. Before
  the first transport, between two, after the last: in each, the operator is
  on the ground at the airport the previous transport landed at (the first
  period at the first transport's origin). Transports come from the TripIt
  schedule and from any caller that knows more (the drive engine passes byAir's
  flights): the November trips' flights lived in byAir alone, so a schedule-only
  model never learned the operator had left home (#335). A journey both carry
  keeps the caller's copy, which carries byAir's live times. A caller's copy
  that cannot name its route takes the route of the schedule copy it shares a
  booked departure with; overlapping a schedule copy with no departure in
  common, it is one flight or two, and the itinerary refuses to guess
  (`AmbiguousTransport`).
- **Lodging stays** (check-in to check-out, paired by hotel) are nominal: TripIt
  stamps a standard check-in hour whether or not he can be there yet. Each stay
  belongs to the ground period it overlaps most, and counts only inside it. A
  hotel in the trip's city reached by a 17:00 flight starts when that flight
  lands, however early its check-in stamp; an airport hotel slept in before an
  early flight belongs to the period before that flight.

Position at an instant, in its ground period:

1. a stay covering it: that lodging;
2. home, when the period began with a landing at a home airport; or, for the
   first period (before any transport) and whenever home airports are unknown,
   when no trip covers the day or the trip covering it has not begun (its first
   transport or stay is still ahead, or it has none booked);
3. otherwise away: the lodging he last checked out of on this trip (between the
   legs of a journey, or between a check-out and the next check-in), else the
   trip's location, else unresolved (no address).

`home_airports` are the profile's `home_airport` codes. Without them, a begun
trip reads as away until its span ends.

Pure and stdlib-only: no clock, no file, no network. `trip_origin` wraps it for
callers holding a schedule.
"""

from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_BUNDLE_DIR = Path(__file__).resolve().parent
if str(_BUNDLE_DIR) not in sys.path:
    sys.path.insert(0, str(_BUNDLE_DIR))

# E402: the shared lodging module resolves only after the sys.path insert above.
from lodging import CHECK_IN, CHECK_OUT, hotel_name, lodging_role, trip_ref  # noqa: E402

# A flight segment's route in its summary or description, e.g. "WN716 BNA to SAT".
ROUTE_RE = re.compile(r"\b([A-Z]{3})\s+to\s+([A-Z]{3})\b")

# Record types that move the operator between places.
_TRANSPORT_TYPES = frozenset({"Flight", "Rail"})

# Two records of one transport (the feed repeats a flight, byAir and TripIt both
# carry it) depart within this of each other between the same places.
_SAME_TRANSPORT = timedelta(hours=6)

# A stay with a check-in but no check-out, or the reverse, is bounded by the
# trip covering its one known end, else by this much from that end.
_OPEN_STAY = timedelta(days=1)

# A check-in with no check-out belongs to the ground period it falls in when
# at least this long remains before that period's departure: a night slept
# there, an airport hotel before an early flight. Less, and the departure is
# the flight to it: its nominal check-in came before he could arrive.
_SLEPT_BEFORE_DEPARTURE = timedelta(hours=6)

# Short room bookings take precedence over a typical full hotel booking.
_DAY_USE_THRESHOLD = timedelta(hours=20)
_LOG = logging.getLogger(__name__)

CANCELLED = "cancelled"
DIVERTED = "diverted"

HOME = "home"
LODGING = "lodging"
TRIP_LOCATION = "trip_location"
UNRESOLVED = "unresolved"
ATTENDANCE = "attendance"


@dataclass(frozen=True)
class Transport:
    """One flight or train: UTC `departs` / `arrives` (live when the source
    knows them), IATA `origin` / `destination` when known (a train carries
    none). `scheduled` is the booked departure when it differs from `departs`,
    so a delayed flight still matches the schedule's copy of it. `status` is
    `cancelled` (moves nobody, and takes the schedule's copy with it) or
    `diverted` (landed somewhere other than `destination`), else None."""

    departs: datetime
    arrives: datetime
    origin: str | None = None
    destination: str | None = None
    scheduled: datetime | None = None
    status: str | None = None


@dataclass(frozen=True)
class Position:
    """Where the operator is: `address` (None when unresolved), the rule that
    placed him (`source`: home / lodging / trip_location / unresolved), and a
    human `detail` for diagnostics."""

    address: str | None
    source: str
    detail: str | None = None


@dataclass(frozen=True)
class AirportStop:
    airport: str
    landed: datetime
    departs: datetime


@dataclass(frozen=True)
class AttendanceScope:
    """Row-2 occurrence dates opt in to checkout-aware base availability."""

    identity: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class AttendancePresence:
    """Explicit owner-grounded day window supplied by the attendance adapter."""

    identity: str
    start: datetime
    end: datetime
    day_end: datetime
    address: str


@dataclass(frozen=True)
class _Stay:
    start: datetime
    end: datetime
    address: str | None  # None: booked, but TripIt gave no address
    name: str
    open_end: bool = False  # no check-out record
    open_start: bool = False  # no check-in record (a stay in progress)
    # False for a piece of a stay that resumes in a later period (a side trip
    # away from a kept hotel): its end is a departure, not a check-out.
    checked_out: bool = True
    start_local: datetime | None = None
    day_use: bool = False
    first_night: datetime | None = None
    zone_unresolved: bool = False
    booking_uid: str = ""


@dataclass(frozen=True)
class _Period:
    start: datetime | None  # None: open to the past
    end: datetime | None  # None: open to the future
    airport: str | None
    stays: tuple[_Stay, ...] = ()
    # The booked departure that ends the period: which journey reaches a stay is
    # read off the booking, so a delay never moves a hotel across its flight.
    booked_end: datetime | None = None

    def contains(self, at: datetime) -> bool:
        return (self.start is None or self.start <= at) and (self.end is None or at < self.end)


@dataclass(frozen=True)
class _Trip:
    start: date
    end: date
    location: str | None
    summary: str


def parse_time(value: object) -> datetime | None:
    """A schedule `start` / `end` as a UTC instant, else None. A date-only value
    reads as that day's midnight UTC; a naive one as UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _timed(value: object) -> datetime | None:
    """A TIMED schedule value as an instant: a date-only one carries no time of
    day, and read as midnight it would place a departure hours early."""
    if not (isinstance(value, str) and "T" in value):
        return None
    return parse_time(value)


def flight_route(record: dict) -> tuple[str, str] | None:
    """`(origin, destination)` IATA codes from a flight record's text, else None."""
    for field in ("description", "summary"):
        text = record.get(field)
        if isinstance(text, str):
            match = ROUTE_RE.search(text)
            if match:
                return match.group(1), match.group(2)
    return None


def schedule_transports(schedule: list[dict] | None) -> list[Transport]:
    """The timed flights and trains in a TripIt schedule."""
    out: list[Transport] = []
    for record in schedule or []:
        if not isinstance(record, dict) or record.get("type") not in _TRANSPORT_TYPES:
            continue
        departs, arrives = _timed(record.get("start")), _timed(record.get("end"))
        if departs is None or arrives is None or arrives <= departs:
            continue
        route = flight_route(record) if record.get("type") == "Flight" else None
        out.append(
            Transport(
                departs=departs,
                arrives=arrives,
                origin=route[0] if route else None,
                destination=route[1] if route else None,
            )
        )
    return out


class AmbiguousTransport(ValueError):
    """A caller's transport that cannot name its route, overlapping a routed
    schedule copy it shares no booked departure with: one journey or two, and
    keeping both would let the schedule's booked times override the caller's."""


def _dedupe(preferred: list[Transport], rest: list[Transport]) -> list[Transport]:
    """One transport per physical journey, ordered by departure. A journey
    both lists carry keeps its `preferred` copy: the caller's byAir flights
    carry live times, the schedule's copy only the booked ones."""
    kept: list[Transport] = []
    preferred = [_routed(transport, rest) for transport in preferred]
    for transport in sorted(preferred, key=_by_departure) + sorted(rest, key=_by_departure):
        if any(_same_journey(other, transport) for other in kept):
            continue
        kept.append(transport)
    return sorted((t for t in kept if t.status != CANCELLED), key=_by_departure)


def _routed(transport: Transport, schedule: list[Transport]) -> Transport:
    """`transport` with the route of the schedule copy it is, when it names
    less of the route: its own times and status, the schedule's airports. The
    identity is the booked departure, to the minute. A routed schedule copy
    with no departure in common that overlaps it in time, which no traveller
    can do on two flights, raises `AmbiguousTransport`; one that does not
    overlap may be the next leg. A diverted or cancelled copy keeps what it
    knows."""
    if transport.status is not None or None not in (transport.origin, transport.destination):
        return transport
    candidates = [
        other
        for other in schedule
        if None not in (other.origin, other.destination)
        and transport.origin in (None, other.origin)
        and transport.destination in (None, other.destination)
    ]
    booked = _booked(transport)
    routes = {(o.origin, o.destination) for o in candidates if _booked(o) == booked}
    if len(routes) == 1:
        origin, destination = routes.pop()
        return replace(transport, origin=origin, destination=destination)
    overlapping = [
        o for o in candidates if o.departs < transport.arrives and transport.departs < o.arrives
    ]
    if routes or overlapping:
        raise AmbiguousTransport(
            f"a transport booked {booked.isoformat()} names no route and overlaps "
            f"{len(routes) or len(overlapping)} routed schedule copy(ies) it shares "
            "no booked departure with"
        )
    return transport


def _same_journey(kept: Transport, other: Transport) -> bool:
    """Whether `other` is a copy of the journey `kept` already stands for. A
    route both know matches within `_SAME_TRANSPORT` of the booked departures,
    and a diverted copy (no destination) matches on its origin alone; a train
    or any other copy with an unknown endpoint matches only an exact copy of
    its times that knows no more of the route than it does."""
    if kept.origin is not None and other.origin is not None and kept.origin != other.origin:
        return False
    if None in (kept.origin, kept.destination, other.origin, other.destination):
        if kept.status == DIVERTED and kept.origin is not None:
            return kept.origin == other.origin and _booked_close(kept, other)
        if (kept.origin, kept.destination) != (other.origin, other.destination):
            # One copy knows a route the other does not, and `_routed` already
            # gave a caller's copy the route of the schedule copy it is: these
            # are two journeys, and the known route is never lost.
            return False
        return kept.departs == other.departs and kept.arrives == other.arrives
    if kept.destination != other.destination:
        return False
    return _booked_close(kept, other)


def _booked(transport: Transport) -> datetime:
    return transport.scheduled or transport.departs


def _booked_close(a: Transport, b: Transport) -> bool:
    return abs(_booked(a) - _booked(b)) <= _SAME_TRANSPORT


def _by_departure(transport: Transport) -> tuple[datetime, datetime]:
    return (transport.departs, transport.arrives)


def _trips(schedule: list[dict]) -> list[_Trip]:
    trips = []
    for record in schedule:
        if not isinstance(record, dict) or record.get("type") != "Trip":
            continue
        start, end = parse_time(record.get("start")), parse_time(record.get("end"))
        if start is None or end is None or end < start:
            continue
        location = record.get("location")
        trips.append(
            _Trip(
                start=start.date(),
                end=end.date(),
                location=location.strip()
                if isinstance(location, str) and location.strip()
                else None,
                summary=str(record.get("summary") or "trip"),
            )
        )
    return trips


def _trip_on(trips: list[_Trip], day: date) -> _Trip | None:
    """The trip whose date span covers `day`, the latest-starting one when several
    do. The span is inclusive at both ends."""
    covering = [trip for trip in trips if trip.start <= day <= trip.end]
    return max(covering, key=lambda trip: trip.start) if covering else None


def _local_clock(record: dict) -> datetime | None:
    zone = record.get("timezone") or record.get("time_zone")
    instant = _timed(record.get("start"))
    if instant is not None and isinstance(zone, str):
        try:
            return instant.astimezone(ZoneInfo(zone))
        except (ValueError, ZoneInfoNotFoundError):
            pass
    clock = record.get("start_local")
    if isinstance(clock, str):
        try:
            local = datetime.fromisoformat(clock)
            return local if local.tzinfo else None
        except ValueError:
            pass
    return None


def _stays(schedule: list[dict], trips: list[_Trip]) -> list[_Stay]:
    """Lodging stays: each check-in paired with the next check-out of the same
    hotel on the same trip (its TripIt trip URL, else the trip wrapper the
    record falls in), or one record spanning the stay when it carries neither
    prefix. A
    check-in without a check-out ends with its trip, a check-out without a
    check-in starts with its trip (a stay in progress, whose check-in the feed
    has dropped); outside any trip, `_OPEN_STAY` from the known end. A stay with
    no address still marks where the operator sleeps, with no address to drive
    to."""
    events: list[tuple[datetime, str, str, str | None, tuple, datetime | None, str]] = []
    stays: list[_Stay] = []
    for record in schedule:
        if not isinstance(record, dict) or record.get("type") != "Lodging":
            continue
        location = record.get("location")
        address = location.strip() if isinstance(location, str) and location.strip() else None
        local = _local_clock(record)
        uid = str(record.get("uid") or "")
        when, role = parse_time(record.get("start")), lodging_role(record.get("summary"))
        if role is None:
            # No check-in / check-out prefix: one record spanning the whole stay,
            # or, with no end after its start, a check-in.
            start, end = _timed(record.get("start")), _timed(record.get("end"))
            name = str(record.get("summary") or "lodging")
            if start is not None and end is not None and end > start:
                stays.append(
                    _Stay(
                        start=start,
                        end=end,
                        address=address,
                        name=name,
                        start_local=local,
                        booking_uid=uid,
                    )
                )
            elif when is not None:
                events.append(
                    (
                        when,
                        CHECK_IN,
                        name,
                        address,
                        _pair_key(record, when, trips, name),
                        local,
                        uid,
                    )
                )
            continue
        name = hotel_name(record.get("summary"))
        if when is None or name is None:
            continue
        events.append((when, role, name, address, _pair_key(record, when, trips, name), local, uid))
    events.sort(key=lambda event: event[0])

    used: set[int] = set()
    for index, (when, role, name, address, key, local, uid) in enumerate(events):
        if role != CHECK_IN or index in used:
            continue
        out_index = next(
            (
                j
                for j in range(index + 1, len(events))
                if j not in used and events[j][1] == CHECK_OUT and events[j][4] == key
            ),
            None,
        )
        open_end = out_index is None
        if out_index is not None:
            used.add(out_index)
            end = events[out_index][0]
            address = address or events[out_index][3]
        else:
            trip = _trip_on(trips, when.date())
            end = (
                datetime.combine(trip.end + timedelta(days=1), datetime.min.time(), UTC)
                if trip is not None
                else when + _OPEN_STAY
            )
        used.add(index)
        if end > when:
            stays.append(
                _Stay(
                    start=when,
                    end=end,
                    address=address,
                    name=name,
                    open_end=open_end,
                    start_local=local,
                    booking_uid=uid,
                )
            )
    for index, (when, role, name, address, _key, _, uid) in enumerate(events):
        if role != CHECK_OUT or index in used:
            continue
        trip = _trip_on(trips, when.date())
        start = (
            datetime.combine(trip.start, datetime.min.time(), UTC)
            if trip is not None
            else when - _OPEN_STAY
        )
        if start < when:
            stays.append(
                _Stay(
                    start=start,
                    end=when,
                    address=address,
                    name=name,
                    open_start=True,
                    booking_uid=uid,
                )
            )
    return stays


def _pair_key(record: dict, when: datetime, trips: list[_Trip], name: str) -> tuple:
    """What ties a check-in to its check-out: the hotel on one trip."""
    ref = trip_ref(record.get("description"))
    if ref is None:
        trip = _trip_on(trips, when.date())
        ref = (trip.start, trip.summary) if trip is not None else None
    return (ref, name)


def _overlap(stay: _Stay, period: _Period) -> timedelta:
    start = stay.start if period.start is None else max(stay.start, period.start)
    end = stay.end if period.end is None else min(stay.end, period.end)
    return max(end - start, timedelta(0))


def _home_periods(stay: _Stay, periods: list[_Period], home_airports: frozenset[str]) -> list[int]:
    """The indexes of the ground periods a stay belongs to.

    One with only a check-out belongs to the period it is checked out of: the
    one it ends in, or, checked out while in the air, the one before; from
    there it moves back past each period that began within
    `_SLEPT_BEFORE_DEPARTURE` of the check-out (the landing home, a
    connection). One with only a check-in belongs to the period it starts in,
    or to the next one when it falls in the air; from there it moves on past
    each period whose booked departure comes within `_SLEPT_BEFORE_DEPARTURE`
    of the check-in or of its landing (a flight to it, a connection). A stay
    with both ends belongs where it overlaps most. Each also belongs to every
    other period it overlaps at that same airport: a hotel kept through a side
    trip is home base before it and after it. Never at a home airport: a
    landing there is the journey's end (the airport hotel the night before a
    flight is not where he returns)."""
    primary = _primary_period(stay, periods)
    if primary is None:
        return []
    base = periods[primary].airport
    if base in home_airports:
        base = None
    return [
        i
        for i, period in enumerate(periods)
        if i == primary
        or (base is not None and period.airport == base and _overlap(stay, period) > timedelta(0))
    ]


def _primary_period(stay: _Stay, periods: list[_Period]) -> int | None:
    """The one period `_home_periods` starts from (see there)."""
    last = len(periods) - 1
    if stay.open_start:
        moment = stay.end - timedelta(seconds=1)
        index = next((i for i, p in enumerate(periods) if p.contains(moment)), None)
        if index is None:
            index = max(
                (i for i, p in enumerate(periods) if p.end is not None and p.end <= stay.end),
                default=None,
            )
        # A check-out too soon after a landing to have slept there is the
        # hotel he flew away from (home, a connection): back to the ground
        # before that flight.
        while index is not None and index > 0:
            landed = periods[index].start
            if landed is None or stay.end - landed >= _SLEPT_BEFORE_DEPARTURE:
                break
            index -= 1
        return index
    if stay.open_end:
        index = next(
            (
                i
                for i, p in enumerate(periods)
                if p.contains(stay.start) or (p.start is not None and p.start > stay.start)
            ),
            None,
        )
        if index is None:
            return None
        while index < last:
            period = periods[index]
            begins = stay.start if period.start is None else max(stay.start, period.start)
            ends = period.booked_end or period.end
            if ends is None or ends - begins >= _SLEPT_BEFORE_DEPARTURE:
                break
            index += 1
        return index
    overlaps = [_overlap(stay, period) for period in periods]
    best = max(range(len(periods)), key=lambda i: overlaps[i])
    return best if overlaps[best] > timedelta(0) else None


def _ground_periods(transports: list[Transport]) -> list[_Period]:
    bounds: list[tuple[datetime | None, datetime | None, str | None, datetime | None]] = []
    previous: Transport | None = None
    for transport in transports:
        start = previous.arrives if previous is not None else None
        airport = previous.destination if previous is not None else transport.origin
        if start is None or start < transport.departs:
            bounds.append((start, transport.departs, airport, transport.scheduled))
        previous = transport
    bounds.append(
        (
            previous.arrives if previous is not None else None,
            None,
            previous.destination if previous is not None else None,
            None,
        )
    )
    return [_Period(start=s, end=e, airport=a, booked_end=b) for s, e, a, b in bounds]


def _periods(
    transports: list[Transport], stays: list[_Stay], home_airports: frozenset[str]
) -> list[_Period]:
    """The ground periods between transports, each holding the stays that
    overlap it more than any other period, cut to the period."""
    periods = _ground_periods(transports)
    assigned: dict[int, list[_Stay]] = {}
    for stay in stays:
        indexes = _home_periods(stay, periods, home_airports)
        for index in indexes:
            period = periods[index]
            cut = _Stay(
                start=stay.start if period.start is None else max(stay.start, period.start),
                end=stay.end if period.end is None else min(stay.end, period.end),
                address=stay.address,
                name=stay.name,
                checked_out=index == indexes[-1],
            )
            if cut.end > cut.start:
                assigned.setdefault(index, []).append(cut)
    return [
        _Period(
            start=p.start,
            end=p.end,
            airport=p.airport,
            stays=tuple(sorted(assigned.get(i, []), key=lambda s: s.start)),
            booked_end=p.booked_end,
        )
        for i, p in enumerate(periods)
    ]


def _validate_attendances(attendances: tuple[AttendancePresence, ...]) -> None:
    ordered = sorted(attendances, key=lambda item: item.start)
    for index, item in enumerate(ordered):
        if (
            not item.identity
            or not item.address
            or any(
                t.tzinfo is None or t.utcoffset() is None
                for t in (item.start, item.end, item.day_end)
            )
            or not item.start < item.end <= item.day_end
            or (index and ordered[index - 1].end > item.start)
        ):
            raise ValueError("Invalid or overlapping explicit attendance windows")


class Itinerary:
    """The operator's timeline. Build once per run; ask `position_at` per leg.

    `schedule` is the TripIt record list (None for none), `transports` any
    flights or trains the caller knows beyond it (preferred over the
    schedule's copy of the same journey), `home_address` the static
    residence (None when unconfigured: a home position then has no address),
    `home_airports` the IATA codes of the airports home is reached by.
    """

    def __init__(
        self,
        schedule: list[dict] | None,
        *,
        home_address: str | None,
        home_airports: frozenset[str] = frozenset(),
        transports: list[Transport] | tuple[Transport, ...] = (),
        attendances: tuple[AttendancePresence, ...] = (),
        attendance_scopes: tuple[AttendanceScope, ...] = (),
    ):
        records = [record for record in schedule or [] if isinstance(record, dict)]
        self._home = home_address
        self._home_airports = frozenset(code.strip().upper() for code in home_airports if code)
        self._trips = _trips(records)
        self._transports = _dedupe(list(transports), schedule_transports(records))
        self._periods = _periods(
            self._transports, _stays(records, self._trips), self._home_airports
        )
        self._attendances = attendances
        self._attendance_scopes = attendance_scopes
        _validate_attendances(attendances)

    def _period_index(self, at: datetime) -> int:
        for index, period in enumerate(self._periods):
            if period.contains(at):
                return index
        # In the air: the period he is travelling to.
        return next(
            (
                index
                for index, period in enumerate(self._periods)
                if period.start is not None and period.start > at
            ),
            len(self._periods) - 1,
        )

    def _home_position(self, detail: str | None = None) -> Position:
        return Position(address=self._home, source=HOME, detail=detail)

    def _trip_begun(self, trip: _Trip, at: datetime) -> bool:
        """Whether, by `at`, the operator has left for `trip`: its first transport
        departed or its first stay began. A trip with neither booked has not
        begun: nothing says he left (a local placeholder trip, #314)."""
        starts = [
            t.departs for t in self._transports if trip.start <= t.departs.date() <= trip.end
        ] + [
            stay.start
            for period in self._periods
            for stay in period.stays
            if trip.start <= stay.start.date() <= trip.end
        ]
        return bool(starts) and at >= min(starts)

    def _is_home(self, period: _Period, at: datetime) -> bool:
        """Whether the operator is home at `at`, absent a lodging stay.

        A period that begins with a landing is judged by where he landed: any
        airport but a home one is away, whatever the trip wrappers say (a flight
        the evening before a trip's first day still took him away). A home
        landing is home until a stay begins in that period (a local trip after
        the flight home); then the trip decides. The first period, before any
        transport, reaches back into the past and says nothing by its airport,
        and neither does a period when home airports are unknown: there, home
        with no trip covering the day or while that trip has not begun, away
        once it has."""
        if self._home_airports and period.airport is not None and period.start is not None:
            if period.airport not in self._home_airports:
                return False
            if not any(stay.start <= at for stay in period.stays):
                return True
        trip = _trip_on(self._trips, at.date())
        return trip is None or not self._trip_begun(trip, at)

    def position_at(self, at: datetime) -> Position:
        """Where the operator is at `at` (tz-aware); see the module docstring."""
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Itinerary.position_at: `at` must be timezone-aware (UTC)")
        at = at.astimezone(UTC)
        index = self._period_index(at)
        period = self._periods[index]
        # A grounded conference window cannot put the operator on the ground
        # during a transport. Nominal hotel check-in does not override it.
        if period.contains(at):
            active = [
                item
                for item in self._attendances
                if item.start <= at < item.end and period.contains(item.start)
            ]
            if active:
                item = active[0]
                return Position(item.address, ATTENDANCE, item.identity)
        covering = [stay for stay in period.stays if stay.start <= at < stay.end]
        if covering:
            stay = max(covering, key=lambda s: s.start)
            if stay.address is not None:
                return Position(address=stay.address, source=LODGING, detail=stay.name)
            if any(scope.start <= at < scope.end for scope in self._attendance_scopes):
                return Position(None, UNRESOLVED, f"at {stay.name}, which has no grounded address")
            return self._away_fallback(period, at, f"at {stay.name}, which has no address")
        if self._is_home(period, at):
            return self._home_position()
        left = self._last_checked_out(index, at)
        if left is not None:
            if not any(scope.start <= at < scope.end for scope in self._attendance_scopes):
                return Position(address=left.address, source=LODGING, detail=f"after {left.name}")
            # A window continuing past checkout has no planned return to that
            # released room. Keep its grounded venue for a later same-day leg,
            # including an airport departure after the on-site window ended.
            carry = [
                item
                for item in self._attendances
                if item.end <= at < item.day_end
                and left.end <= item.end
                and period.contains(item.start)
                and period.contains(at)
                and not any(stay.start >= left.end and stay.start <= at for stay in period.stays)
            ]
            if carry:
                item = max(carry, key=lambda item: item.end)
                return Position(item.address, ATTENDANCE, item.identity)
            return Position(
                None, UNRESOLVED, f"after check-out from {left.name}; no grounded next base"
            )
        return self._away_fallback(period, at, None)

    def base_at(self, at: datetime) -> Position:
        """Available home/lodging base, excluding presence and released rooms.

        Commutes use this instead of asking where the operator already is at
        the exact window boundary. It never selects an upcoming reservation.
        """
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Itinerary.base_at requires an aware instant")
        at = at.astimezone(UTC)
        period = self._periods[self._period_index(at)]
        if not period.contains(at):
            return Position(None, UNRESOLVED, "transport in progress")
        covering = [stay for stay in period.stays if stay.start <= at < stay.end]
        if covering:
            stay = max(covering, key=lambda stay: stay.start)
            return Position(stay.address, LODGING, stay.name)
        if self._is_home(period, at):
            return self._home_position()
        return Position(None, UNRESOLVED, "no currently available lodging base")

    def airport_stop_at(self, at: datetime) -> AirportStop | None:
        """A short away stop, bounded by flights into and out of the same airport.

        A booked stay (even without an address), a prior lodging anchor, and
        home all take precedence. A trip label alone does not establish a stop.
        """
        position = self.position_at(at)
        period = self._periods[self._period_index(at)]
        if (
            position.source not in {TRIP_LOCATION, UNRESOLVED}
            or period.stays
            or period.airport is None
            or period.start is None
            or period.end is None
            or not period.contains(at)
            or period.end - period.start >= timedelta(days=1)
        ):
            return None
        if not any(
            flight.departs == period.end and flight.origin == period.airport
            for flight in self._transports
        ):
            return None
        return AirportStop(period.airport, period.start, period.end)

    def lodging_checked_out(self, at: datetime) -> bool:
        """Positive released-room evidence, never an absence-based inference."""
        at = at.astimezone(UTC)
        index = self._period_index(at)
        period = self._periods[index]
        return (
            period.contains(at)
            and not any(stay.start <= at < stay.end for stay in period.stays)
            and self._last_checked_out(index, at) is not None
        )

    def addressable_lodging_in_period(self, at: datetime) -> Position | None:
        """Addressable lodging of the ground period `at` belongs to (or is flying to).

        A covering stay wins: with an address it is returned; without one this
        returns None so the existing annotated fallback applies. The next
        addressable stay in that period is used only when no stay covers `at`
        and none has ended yet (arrival before the first check-in), and then only
        the first upcoming stay, never a later one past an unaddressed stay;
        between two stays it returns None rather than guess a hotel. Never changes
        `position_at`, never returns a prior trip's lodging, and never falls
        back to the trip-city centroid.
        """
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError(
                "Itinerary.addressable_lodging_in_period: `at` must be timezone-aware (UTC)"
            )
        at = at.astimezone(UTC)
        period = self._periods[self._period_index(at)]
        covering = [stay for stay in period.stays if stay.start <= at < stay.end]
        if covering:
            stay = max(covering, key=lambda s: s.start)
            if stay.address is None:
                return None
            return Position(address=stay.address, source=LODGING, detail=stay.name)
        if any(stay.end <= at for stay in period.stays):
            return None
        upcoming = [stay for stay in period.stays if stay.end > at]
        if not upcoming:
            return None
        stay = min(upcoming, key=lambda s: s.start)
        if stay.address is None:
            return None
        return Position(address=stay.address, source=LODGING, detail=stay.name)

    def _last_checked_out(self, index: int, at: datetime) -> _Stay | None:
        """The lodging last checked out of before `at`, in this away period or the
        away periods before it: between two legs of one journey, and after a
        check-out before the next check-in, that hotel is still the anchor. Only
        a stay of the trip covering `at` counts, so an earlier trip's hotel never
        anchors this one; with no trip, only this period's. The search stops at a
        period spent at home."""
        trip = _trip_on(self._trips, at.date())
        for i in range(index, -1, -1):
            period = self._periods[i]
            if i < index and (trip is None or self._is_home(period, period.end or at)):
                return None
            left = [
                s
                for s in period.stays
                if s.end <= at
                and s.checked_out
                and s.address is not None
                and (trip is None or s.end.date() >= trip.start)
            ]
            if left:
                return max(left, key=lambda s: s.end)
        return None

    def _away_fallback(self, period: _Period, at: datetime, why: str | None) -> Position:
        """Away with no lodging address: the trip's location, else unresolved."""
        trip = _trip_on(self._trips, at.date())
        if trip is not None and trip.location is not None:
            return Position(address=trip.location, source=TRIP_LOCATION, detail=why or trip.summary)
        where = trip.summary if trip is not None else f"near {period.airport or 'an unknown place'}"
        return Position(
            address=None,
            source=UNRESOLVED,
            detail=f"away ({where}) with no lodging or trip location at {at.isoformat()}",
        )


STAY = "stay"
VENUE = "venue"
HUB = "hub"
IN_TRANSIT = "in_transit"
PASS_THROUGH = "pass_through"


@dataclass(frozen=True)
class Place:
    kind: str
    address: str | None
    attendance_identity: str | None = None
    lodging_state: Literal["released", "occupied", "upcoming"] | None = None
    zone_unresolved: bool = False


@dataclass(frozen=True)
class Transit:
    transport: Transport

    @property
    def end(self) -> datetime:
        return self.transport.arrives


@dataclass(frozen=True)
class Ground:
    start: datetime | None
    end: datetime | None
    hub: str | None
    kind: str
    stays: tuple[_Stay, ...]


def _first_night(local: datetime) -> datetime:
    """Advance in local wall time so ZoneInfo applies the offset at 02:00."""
    night = local.replace(hour=2, minute=0, second=0, microsecond=0, fold=0)
    if night <= local:
        night += timedelta(days=1)
    return night.astimezone(UTC)


def _segments(
    flights: list[Transport],
    stays: list[_Stay],
    home_airports: frozenset[str],
    hub_zones: dict[str, ZoneInfo],
) -> tuple[Ground | Transit, ...]:
    periods = _ground_periods(flights)
    assigned: list[list[_Stay]] = [[] for _ in periods]
    # Keep booked check-in order even when several occupancy starts clamp to arrival.
    for stay in sorted(stays, key=lambda s: (s.start, s.booking_uid, s.name, s.address or "")):
        # The first ground ending after check-in owns it, including airborne check-ins.
        owner = next(i for i, p in enumerate(periods) if p.end is None or stay.start < p.end)
        period = periods[owner]
        start = max(stay.start, period.start or stay.start)
        end = min(stay.end, period.end or stay.end)
        if start >= end:
            continue

        clock_zone = stay.start_local.tzinfo if stay.start_local else None
        zone = (
            clock_zone if isinstance(clock_zone, ZoneInfo) else hub_zones.get(period.airport or "")
        )
        zone_unresolved = zone is None
        if zone_unresolved:
            _LOG.warning(
                "zone_unresolved: computing lodging night with a fixed offset at %s",
                period.airport or "unknown hub",
            )
        local = stay.start.astimezone(zone or clock_zone or UTC)
        assigned[owner].append(
            replace(
                stay,
                start=start,
                end=end,
                day_use=stay.end - stay.start < _DAY_USE_THRESHOLD,
                first_night=_first_night(local),
                zone_unresolved=zone_unresolved,
            )
        )

    segments: list[Ground | Transit] = []
    flight_index = 0
    for period, rooms in zip(periods, assigned, strict=True):
        hub = period.airport if period.start is not None else None
        if period.start is None or hub in home_airports:
            kind = HOME
        else:
            kind = STAY if rooms else PASS_THROUGH
        # Consecutive flights may have no intervening ground.
        while flight_index < len(flights) and (
            period.end is None or flights[flight_index].departs < period.end
        ):
            segments.append(Transit(flights[flight_index]))
            flight_index += 1
        segments.append(Ground(period.start, period.end, hub, kind, tuple(rooms)))
    return tuple(segments)


class Timeline:
    """Flight-bounded positions (#446). Trip wrappers never establish a base."""

    def __init__(
        self,
        schedule: list[dict] | None,
        *,
        home_address: str | None,
        home_airports: frozenset[str] = frozenset(),
        hub_zones: dict[str, ZoneInfo] | None = None,
        transports: list[Transport] | tuple[Transport, ...] = (),
        attendances: tuple[AttendancePresence, ...] = (),
        attendance_scopes: tuple[AttendanceScope, ...] = (),
    ):
        _validate_attendances(attendances)
        self._home = home_address
        self._attendances = attendances
        self._scopes = attendance_scopes
        records = [r for r in schedule or [] if isinstance(r, dict)]
        # Only flights have hub identities today.
        scheduled = schedule_transports([r for r in records if r.get("type") == "Flight"])
        self.segments = _segments(
            _dedupe(list(transports), scheduled),
            _stays(records, []),
            frozenset(code.strip().upper() for code in home_airports if code),
            hub_zones or {},
        )

    def at(self, at: datetime, presence: bool = True) -> Place:
        """Resolve an aware instant in its half-open segment, optionally ignoring venues."""
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Timeline.at requires a timezone-aware instant")
        at = at.astimezone(UTC)
        # Segment ends are exclusive and the final ground is open-ended.
        segment = next(s for s in self.segments if s.end is None or at < s.end)
        if isinstance(segment, Transit):
            return Place(IN_TRANSIT, None)
        windows = [
            item
            for item in self._attendances
            if presence
            and item.start <= at < item.day_end
            and (segment.start is None or item.end > segment.start)
        ]
        for item in windows:
            if at < item.end:
                return Place(VENUE, item.address, item.identity)
        if not segment.stays:
            return Place(HOME, self._home) if segment.kind == HOME else Place(HUB, segment.hub)
        active = (s for s in reversed(segment.stays) if s.start <= at < s.end)
        room = max(active, key=lambda s: s.day_use, default=None)
        if room:
            return Place(
                STAY, room.address, lodging_state="occupied", zone_unresolved=room.zone_unresolved
            )
        if at < segment.stays[0].start:
            return Place(
                STAY,
                segment.stays[0].address,
                lodging_state="upcoming",
                zone_unresolved=segment.stays[0].zone_unresolved,
            )
        left = next(stay for stay in reversed(segment.stays) if stay.start <= at)
        if windows:
            latest = max(windows, key=lambda item: item.end)
            if left.end <= latest.end and any(
                scope.identity == latest.identity and scope.start <= at < scope.end
                for scope in self._scopes
            ):
                return Place(VENUE, latest.address, latest.identity)
        return Place(
            STAY, left.address, lodging_state="released", zone_unresolved=left.zone_unresolved
        )
