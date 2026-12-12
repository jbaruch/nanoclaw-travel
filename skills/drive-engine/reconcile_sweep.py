#!/usr/bin/env python3
"""Drive-engine precheck — the LIVE unified reconcile (airport + meeting + lodging).

The one engine that manages every `Drive:` block. On each ~30-min sweep it:

1. builds the airport drive legs from the byAir ∪ TripIt itinerary (R2 union, so a
   flight tracked by either source survives; storms suppressed, connections
   handled, origins resolved at the right instant), suppressing a trivial leg only
   when its boarding block exists on the byAir calendar (V3);
2. builds the meeting drive legs from the calendar (drive-planner's proven scan),
   masking flight events out by IDENTITY only (R5 — a ground meeting overlapping a
   redeye survives), with travel-away suppression so a home drive is never invented
   while abroad;
3. builds the getting-there legs of a flight-less trip — home→lodging and back —
   for trips the drive time (or the operator) says are drives, asking once when it
   is ambiguous (#231; `lodging_source`, `drive_decision`);
4. diffs all three against the calendar's current blocks in ONE reconcile; and
5. APPLIES the plan — creating, updating, and deleting its own blocks — unless
   `DRIVE_ENGINE_SHADOW` is set, in which case it renders the plan to stderr and
   writes nothing (#183; the dry run that de-risks a block-shape cutover).

The engine's own blocks carry the unified codec.

`build_plan` is the testable core (injected resolvers, no I/O). `main` wires the
real clients and is the OUTER PROCESS BOUNDARY — it fails CLOSED to a no-wake
payload on any error so a transient outage skips one sweep.
"""

from __future__ import annotations

import json
import os
import re
import sys
import traceback
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_BUNDLE_DIR = Path(__file__).resolve().parent
if str(_BUNDLE_DIR) not in sys.path:
    sys.path.insert(0, str(_BUNDLE_DIR))

# The engine bootstraps the fixed native travel-core bundle (contained source
# sibling in a checkout) before the attendance adapter imports its pure types.
from engine import AirportInfo, build_reconcile_plan, itinerary_for  # noqa: E402

# isort: split
# E402: these bundle-local imports resolve only after the bootstrap above.
from airport_facts_cache import StaticAirport, load_static_facts, store_static_facts  # noqa: E402
from attendance_source import attendance_desired_blocks  # noqa: E402
from block_codec import ParsedBlock, canonical_flight_key, parse_block  # noqa: E402
from calendar_apply import ApplyResult, apply_plan  # noqa: E402
from drive_decision import VERDICT_FLY, load_verdicts, mark_asked, prune, record_drive_time  # noqa: E402
from flight_identity import DEFAULT_IDENTITY_TOLERANCE, Flight, MergedFlight, merge_flights  # noqa: E402
from flight_mask import flight_codes, is_flight_event, known_flight_codes  # noqa: E402
from itinerary import (  # noqa: E402
    CANCELLED,
    TRIP_LOCATION,
    AmbiguousTransport,
    Itinerary,
    Transport,
)
from lodging_source import (  # noqa: E402
    DriveTrip,
    classification_drives,
    context_from_blocks,
    driving_trips,
    find_drive_trips,
    lodging_desired_blocks,
    meetings_on_trip,
)
from meeting_source import (  # noqa: E402
    OVERLAP_NOTICE_KIND,
    ROAD_TRIP_MAX,
    TripPresence,
    booked_trips,
    exclude_drive_block_events,
    meeting_desired_blocks,
)
from normalize import flight_from_byair  # noqa: E402
from postarrival import PostarrivalMeeting, postarrival_meetings_from  # noqa: E402
from prep_window import PrepWindows, prep_targets  # noqa: E402
from reconcile import DesiredBlock, HeldLeg, ReconcilePlan, RouteAdmission  # noqa: E402
from shadow import plan_counts, render_plan  # noqa: E402
from tripit_flights import flights_from_schedule  # noqa: E402
from unplanned_notices import due_notices  # noqa: E402

if TYPE_CHECKING:
    from conference_attendance import Attendance
    from lodging_source import TripPlan
    from maps_client import MapsClient, TravelTime

RouteFn = Callable[[str, str], "timedelta | None"]

# An airport endpoint routed by name (`engine._airport_place`) because byAir gave
# no coordinates for it.
_TEXT_AIRPORT = re.compile(r"[A-Z]{3} airport")

SWEEP_WINDOW = timedelta(days=14)

# Shadow / dry-run opt-in (#156 R4): plan and render, write nothing. Lets a
# block-shape change be validated against the production calendar before the
# cutover applies anything. The rendering itself lives in `shadow.py`.
_SHADOW_ENV = "DRIVE_ENGINE_SHADOW"
_UNBOUNDED_APPLY_ENV = "DRIVE_ENGINE_UNBOUNDED_APPLY"
_ENV_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Wall-clock budget for the APPLY (write) phase only. There is no plan-phase
# deadline: `reconcile_sweep` is a deterministic script with no LLM to bound, so
# a valid, fully-computed plan is never abandoned (#211 — the old 15s plan budget
# raised `PlanBudgetExceeded` on a good plan and froze the calendar for days).
# The plan phase runs to completion, bounded only by the per-call network
# timeouts below.
#
# Scheduled writes keep a short bound so a large cleanup plan returns a payload
# and releases the maintenance slot. The budget is fixed and independent of plan
# duration. `DRIVE_ENGINE_UNBOUNDED_APPLY=1` disables only this write bound for an
# operator-run repair sweep; network calls retain their per-call timeouts.
_APPLY_PHASE_BUDGET_SECONDS = 20.0

# Per-call timeout for the sweep's own maps client (the shared default is 10s).
# The real watchdog against a hung provider now that there is no plan deadline: a
# single `travel_time` may dispatch one Google call, two geocodes (plus
# one street-address retry each), and a TomTom route. TomTom pacing and 429
# retries add time. A leg that times out retries next sweep.
_SWEEP_MAPS_TIMEOUT_SECONDS = 4.0

# Per-call timeout for the sweep's byAir client (the shared default is 30s). The
# watchdog against a hung `get_airport`: on a cache miss the sweep resolves each
# first-seen airport over the network, so an unbounded call could run to the host
# kill. A timed-out fetch is handled by `_resolve_one_airport`: it degrades to the
# cached static facts when they exist (only the live delay nudge is lost), or —
# with no cache — raises `AirportUnresolved` to fail the WHOLE sweep closed rather
# than drop the flight into a partial plan. Either way the cycle retries next
# sweep (idempotent). Warm sweeps hit the persisted static-facts cache and make no
# byAir call at all (#211).
_SWEEP_BYAIR_TIMEOUT_SECONDS = 6.0

# How close to departure a flight must be for the sweep to refresh its departure
# airport's live `delay.index` congestion nudge from byAir. Outside this window
# the nudge is noise (byAir's delay index is a near-term signal) and the airport
# resolves from the static-facts cache with no network call; inside it, the sweep
# pays one `get_airport` to keep the departure-clearance buffer honest (#211).
_DELAY_FRESHNESS_WINDOW = timedelta(hours=24)


class _SweepMaps:
    """Share directed-pair evidence and hold Google quota for one sweep."""

    def __init__(self, maps: MapsClient):
        self._maps = maps
        self._estimates: dict[tuple[str, str], TravelTime] = {}
        self._failures: dict[tuple[str, str], tuple[str, str, bool]] = {}
        self._google_held = False
        # Routes TomTom answered 429 for this sweep (#435): transient.
        self.rate_limited_pairs: set[tuple[str, str]] = set()
        self.quota_unknown_pairs: set[tuple[str, str]] = set()

    def _hold_google(self) -> None:
        self._google_held = True
        # A route caller may already have cached None after rejecting a
        # text-airport fallback, so refresh its quota status at the hold.
        self.quota_unknown_pairs.update(
            pair
            for pair, estimate in self._estimates.items()
            if estimate.source != "google" and _has_text_airport(pair)
        )

    def travel_time(self, origin: str, destination: str) -> TravelTime:
        from maps_client import MapsError

        key = (origin, destination)
        if key in self._estimates:
            return self._estimates[key]
        if key in self._failures:
            status, message, definitive = self._failures[key]
            raise MapsError(status, message, definitive_no_route=definitive)
        try:
            if self._google_held:
                estimate = self._maps.travel_time(origin, destination, skip_provider="google")
            else:
                estimate = self._maps.travel_time(
                    origin, destination, on_google_quota=self._hold_google
                )
        except (MapsError, urllib.error.URLError, TimeoutError) as exc:
            if any(
                isinstance(err, urllib.error.HTTPError) and err.code == 429
                for err in (exc, exc.__cause__)
            ):
                self.rate_limited_pairs.add(key)
            if self._google_held:
                # TomTom alone cannot prove no route while Google is withheld.
                self.quota_unknown_pairs.add(key)
                status, message = "SWEEP_QUOTA_HELD", "Routing unknown with Google held"
                self._failures[key] = (status, message, False)
                raise MapsError(status, message, definitive_no_route=False) from exc
            # Share the exhausted attempt with other sweep callers, without
            # promoting an unknown result to no-route evidence.
            if isinstance(exc, MapsError):
                self._failures[key] = (exc.status, exc.message, exc.definitive_no_route)
            else:
                self._failures[key] = ("SWEEP_ROUTE_UNKNOWN", str(exc), False)
            raise
        # Share the estimate unchanged. The router still requires a Google
        # source for a text-airport drive.
        self._estimates[key] = estimate
        if estimate.source != "google" and self._google_held and _has_text_airport(key):
            self.quota_unknown_pairs.add(key)
        else:
            self.quota_unknown_pairs.discard(key)
        return estimate


def _has_text_airport(pair: tuple[str, str]) -> bool:
    return any(_TEXT_AIRPORT.fullmatch(place) for place in pair)


def attendance_nearby(
    events: list[dict],
    attendances,
    maps,
    radius_meters: int,
    *,
    quota_unknown: Callable[[tuple[str, str]], bool] | None = None,
) -> frozenset[tuple[str, str]]:
    """(venue, location) pairs of in-window row-2 events whose driving distance
    from the venue is within `radius_meters`: another room of the same venue
    (#373). Uses the Distance Matrix the sweep already routes with; each pair
    is asked once per sweep, and an unroutable pair is simply not near."""
    from maps_client import MapsError
    from scan import _is_virtual, _parse_event

    asked: dict[tuple[str, str], bool] = {}
    for raw in events:
        event = _parse_event(raw)
        if (
            not isinstance(raw, dict)
            or event.cancelled
            or event.declined
            or _is_virtual(event.location)
            or not event.location
        ):
            continue
        for row in attendances:
            if (
                row.schema_version != 2
                or not row.venue_locations
                or not row.venue_location
                or not row.covers_time(raw.get("id"), event.start, event.end)
            ):
                continue
            # With no proximity evidence, covers() checks the configured
            # aliases (including the spaced-dash room form) on its own.
            if row.covers(raw.get("id"), event.location, event.start, event.end):
                continue
            pair = (row.venue_location, event.location)
            if pair in asked:
                continue
            try:
                meters = maps.travel_time(*pair).distance_meters
            except (MapsError, urllib.error.URLError, TimeoutError):
                print(
                    "drive-engine: venue distance unavailable; exact labels remain in use",
                    file=sys.stderr,
                )
                meters = None
            if quota_unknown is not None and quota_unknown(pair):
                meters = None
            asked[pair] = isinstance(meters, (int, float)) and 0 <= meters <= radius_meters
    return frozenset(pair for pair, near in asked.items() if near)


def _no_meeting_drives(
    events: list[dict],
    attendances: tuple[Attendance, ...],
    venue_near: frozenset[tuple[str, str]],
    *,
    anchor_for: Callable[[datetime], tuple[str | None, str | None]],
) -> bool:
    """Whether current meeting inputs rule out a new lodging stop.

    Scan excludes appointments at the current anchor from drives and bridges.
    One on-site attendance group also needs neither. Be conservative otherwise:
    an outside event can create a bridge even next to an exact on-site alias.
    """
    from conference_attendance import attendance_for
    from scan import _at_anchor, _is_virtual, _parse_event

    group = None
    for raw in events:
        event = _parse_event(raw)
        if (
            not isinstance(raw, dict)
            or event.marker is not None
            or event.all_day
            or event.cancelled
            or event.declined
            or event.start is None
            or event.end is None
            or not event.location
            or _is_virtual(event.location)
            or _at_anchor(event, anchor_for)
        ):
            continue
        matched = attendance_for(
            attendances, raw.get("id"), event.location, event.start, event.end, near=venue_near
        )
        if matched is None or (group is not None and matched != group):
            return False
        group = matched
    return True


def make_route(
    maps,
    *,
    cache: dict[tuple[str, str], timedelta | None] | None = None,
    distances: dict[tuple[str, str], float] | None = None,
    persisted: dict | None = None,
    now: datetime | None = None,
) -> RouteFn:
    """A memoizing `route(origin, destination) -> timedelta | None`.

    Per `MapsClient`'s own contract ("cache aggressively at the caller level"),
    dedupes identical (origin, destination) pairs within one sweep — an airport
    that is both a departure destination and a transfer origin is routed once, not
    per leg. Traffic is stable across a single sweep, so a cached duration is the
    same answer the provider would return again (#172). A failed route caches None
    too, so a dead endpoint isn't re-attempted every leg.

    With `persisted` and `now`, a successful answer is also kept across sweeps
    (`route_cache`, #437), with a shorter lifetime for scheduled live estimates.

    There is no routing deadline: the plan phase runs to completion (#211).
    Runaway routing is bounded instead by the maps client's per-call timeout
    (`_SWEEP_MAPS_TIMEOUT_SECONDS`) — a hung provider fails the single leg (cached
    as None) rather than stalling the sweep.
    """
    from maps_client import MapsError
    from route_cache import LIVE_ROUTE_HORIZON, ROUTE_TTL, CachedRoute, store_routes

    memo: dict[tuple[str, str], timedelta | None] = {} if cache is None else cache
    # Share one fresh provider answer per pair inside the sweep.
    asked: set[tuple[str, str]] = set()
    live_memo: dict[tuple[str, str], timedelta | None] = {}

    def save(key: tuple[str, str], entry: CachedRoute) -> None:
        if persisted is None or now is None:
            return
        persisted[key] = entry
        try:
            store_routes(persisted, now=now)
        except OSError as exc:
            print(
                f"[drive-engine] route cache not saved ({exc}); next sweep routes live",
                file=sys.stderr,
            )

    def route_at(
        origin: str, destination: str, starts: datetime | None, arrives: datetime | None
    ) -> timedelta | None:
        key = (origin, destination)
        kept = persisted.get(key) if persisted is not None and now is not None else None
        # Near-term means the drive is still ahead and starts within the
        # horizon. An arrival-anchored drive is ahead until its arrival, and its
        # start is estimated from the cached duration (#437).
        live = False
        if now is not None and starts is not None:
            live = timedelta(0) <= starts - now <= LIVE_ROUTE_HORIZON
        elif now is not None and arrives is not None:
            estimate = arrives - timedelta(seconds=kept.seconds) if kept is not None else arrives
            live = arrives >= now and estimate - now <= LIVE_ROUTE_HORIZON
        window = ""
        if starts is not None:
            window = f"start:{starts.astimezone(UTC).isoformat()}"
        elif arrives is not None:
            window = f"arrival:{arrives.astimezone(UTC).isoformat()}"

        if key in asked and live_memo[key] is not None:
            if kept is not None and window:
                windows = kept.windows | {window}
                live_windows = kept.live_windows | {window} if live else kept.live_windows
                if windows != kept.windows or live_windows != kept.live_windows:
                    save(key, replace(kept, windows=windows, live_windows=live_windows))
            return live_memo[key]
        if not live and not window and key in memo:
            return memo[key]
        if kept is not None and now is not None:
            horizon = LIVE_ROUTE_HORIZON if live else ROUTE_TTL
            windows = kept.live_windows if live else kept.windows
            if (
                (not window or window in windows)
                and timedelta(0) <= now - kept.fetched_at < horizon
                and (not live or key not in asked)
            ):
                if distances is not None and kept.km is not None:
                    distances[key] = kept.km
                duration = timedelta(seconds=kept.seconds)
                if not live:
                    memo[key] = duration
                return duration
        if key in asked:
            return live_memo[key]
        asked.add(key)

        def remember(value: timedelta | None) -> timedelta | None:
            # A failed live call holds only near-term callers; untimed and
            # distant callers still use a fresh cached entry this sweep.
            live_memo[key] = value
            if value is not None or not live:
                memo[key] = value
            return value

        try:
            tt = maps.travel_time(origin, destination)
        except (MapsError, urllib.error.URLError, TimeoutError):
            return remember(None)
        if tt.source != "google" and _has_text_airport(key):
            # The backup geocoded "SFO airport" as the town of Airport, MO (#334).
            # A text airport is trusted from the primary only; the leg is held.
            print(
                f"[drive-engine] route {origin} → {destination}: {tt.source} answer for a "
                f"text airport ({tt.origin_resolved} → {tt.destination_resolved}) refused",
                file=sys.stderr,
            )
            return remember(None)
        seconds = (
            tt.in_traffic_seconds if tt.in_traffic_seconds is not None else tt.duration_seconds
        )
        result = timedelta(seconds=seconds)
        from ev_charging import finite

        km = tt.distance_meters / 1000 if finite(tt.distance_meters, 0, 100000000) else None
        if distances is not None and km is not None:
            distances[key] = km
        remember(result)
        if now is not None:
            windows = frozenset({window}) if window else frozenset()
            live_windows = frozenset({window}) if live else frozenset()
            if kept is not None:
                age = now - kept.fetched_at
                if timedelta(0) <= age < ROUTE_TTL:
                    windows |= kept.windows
                if timedelta(0) <= age < LIVE_ROUTE_HORIZON:
                    live_windows |= kept.live_windows
            save(key, CachedRoute(int(seconds), km, now, live_windows, windows))
        return result

    return _Router(route_at)


class _Router:
    """A `RouteFn`; `.at(origin, destination, starts, arrives)` also names when
    the drive starts or must arrive, so a near-term drive is routed live (#437).
    Callers without a time use the plain call and may get a cross-sweep answer."""

    def __init__(
        self,
        route_at: Callable[[str, str, datetime | None, datetime | None], timedelta | None],
    ):
        self.at = route_at

    def __call__(self, origin: str, destination: str) -> timedelta | None:
        return self.at(origin, destination, None, None)


@dataclass(frozen=True)
class ResolvedAirport:
    iata: str | None
    flag: str | None = None
    delay_index: str | None = None
    timezone: str | None = None
    lat: float | None = None
    lon: float | None = None


@dataclass(frozen=True)
class PlanResult:
    plan: ReconcilePlan
    skipped: tuple[str, ...] = field(default_factory=tuple)
    held: tuple[HeldLeg, ...] = field(default_factory=tuple)
    origin_sources: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class SweepFlights:
    """The sweep's flights: byAir records with resolved airports UNIONED with
    TripIt segments (R2), the airport facts they carry, and the records that
    could not be normalized: `skipped` their diagnostics, `unreadable` each one's
    diagnostic and scheduled departure (None when it has none). An airport id
    that does not resolve falls back to the code byAir's poll recorded.
    `unplaced` is each still unreadable flight whose times read, as a
    transport to an unknown place; `blind` names each one no position can
    account for: its times do not read, or it is cancelled with no route."""

    flights: list[Flight]
    airport_info: dict[str, AirportInfo]
    skipped: tuple[str, ...] = ()
    unreadable: tuple[tuple[str, datetime | None], ...] = ()
    unplaced: tuple[Transport, ...] = ()
    blind: tuple[str, ...] = ()


def normalize_flights(
    flight_records: list[dict],
    resolve_airport: Callable[[int], ResolvedAirport | None],
    tripit_flights: list | None = None,
) -> SweepFlights:
    """Normalize the byAir records (airports via `resolve_airport`) and union
    them with the already-normalized `tripit_flights`. Pure over its inputs."""
    flights = list(tripit_flights or [])
    airport_info: dict[str, AirportInfo] = {}
    skipped: list[str] = []
    unreadable: list[tuple[str, datetime | None]] = []
    unplaced: list[Transport] = []
    blind: list[str] = []

    def unread(why: str, record: dict) -> None:
        skipped.append(why)
        unreadable.append((why, _scheduled_departure(record)))
        transport = _unplaced_transport(record)
        if transport is None:
            blind.append(why)
        elif transport.status == CANCELLED:
            # With no route, a cancellation cannot take its scheduled copy
            # with it, and that copy would move him on a flight byAir says
            # never left.
            blind.append(f"{why} (cancelled)")
        else:
            unplaced.append(transport)

    for record in flight_records:
        dep, dep_iata = _airport(resolve_airport, record, "dep")
        arr, arr_iata = _airport(resolve_airport, record, "arr")
        if dep_iata is None or arr_iata is None:
            unread(f"flight {record.get('flight_id')}: unresolved airport(s)", record)
            continue
        try:
            flight = flight_from_byair(record, dep_iata=dep_iata, arr_iata=arr_iata)
        except ValueError as exc:
            unread(str(exc), record)
            continue
        if flight.status != CANCELLED and not _has_span(flight):
            # Left out of the itinerary, its movement would fall to TripIt's
            # booked copy.
            unread(f"flight {record.get('flight_id')}: no arrival after its departure", record)
            continue
        flights.append(flight)
        for airport in (dep, arr):
            if airport is None or airport.iata is None:
                continue  # placed by its polled code; no facts to carry
            airport_info[airport.iata] = AirportInfo(
                flag=airport.flag,
                delay_index=airport.delay_index,
                timezone=airport.timezone,
                lat=airport.lat,
                lon=airport.lon,
            )
    return SweepFlights(
        flights=flights,
        airport_info=airport_info,
        skipped=tuple(skipped),
        unreadable=tuple(unreadable),
        unplaced=tuple(unplaced),
        blind=tuple(blind),
    )


def _airport(
    resolve_airport: Callable[[int], ResolvedAirport | None], record: dict, end: str
) -> tuple[ResolvedAirport | None, str | None]:
    """One end's resolved airport and IATA code. The code is byAir's own polled
    one (`_snapshot_code`) when the id does not resolve; an `AirportUnresolved`
    with no polled code to fall back on still fails the sweep closed."""
    airport_id = record.get(f"{end}_airport_id")
    resolved = None
    if isinstance(airport_id, int):
        try:
            resolved = resolve_airport(airport_id)
        except AirportUnresolved:
            if _snapshot_code(record, end) is None:
                raise
    if resolved is not None and resolved.iata:
        return resolved, resolved.iata
    return resolved, _snapshot_code(record, end)


def _has_span(flight: Flight) -> bool:
    """Whether the flight's live times over its booked ones read as a span."""
    departs = flight.live_dep or flight.scheduled_dep
    arrives = flight.live_arr or flight.scheduled_arr
    return arrives is not None and arrives > departs


def _unplaced_transport(record: dict) -> Transport | None:
    """An unreadable byAir record as a transport to an unknown place: its live
    times over its booked ones and its status, None when neither reads as a
    span. Without a route it takes the route of the schedule copy sharing its
    booked departure; overlapping one with no departure in common, the
    itinerary refuses it (`AmbiguousTransport`) and the sweep plans nothing."""
    snapshot = record.get("last_snapshot")
    snap = snapshot if isinstance(snapshot, dict) else {}
    status = snap.get("computed_status")
    booked = _scheduled_departure(record)
    departs = _instant(snap.get("dep_time")) or booked
    arrives = _instant(snap.get("arr_time")) or _instant(record.get("scheduled_arr_time"))
    if status == CANCELLED and departs is not None:
        return Transport(departs, departs, None, None, scheduled=booked, status=CANCELLED)
    if departs is None or arrives is None or arrives <= departs:
        return None
    return Transport(departs, arrives, None, None, scheduled=booked)


def _snapshot_code(record: dict, end: str) -> str | None:
    """The IATA code byAir's own poll recorded for one end of the flight
    (`last_snapshot.<end>_airport_code`), the fallback when the airport id
    does not resolve."""
    snapshot = record.get("last_snapshot")
    code = snapshot.get(f"{end}_airport_code") if isinstance(snapshot, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z]{3}", code.strip()):
        return code.strip().upper()
    return None


def _instant(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


class FlightsUnplaceable(Exception):
    """A byAir record whose times do not read: no position can account for it,
    so the sweep plans nothing rather than move drives off a false position."""


def require_placeable(flights: SweepFlights) -> None:
    """Raise `FlightsUnplaceable` when any byAir record is `blind`; the outer
    boundary then skips the sweep, applying nothing, with the cause on stderr."""
    if flights.blind:
        raise FlightsUnplaceable(
            "byAir flight record(s) with no readable departure and arrival: "
            + "; ".join(flights.blind)
            + " — fix or remove the flight state file; the next sweep plans again"
        )


def meeting_anchor(itinerary: Itinerary, at: datetime) -> tuple[str | None, str | None]:
    """Where a meeting drive starts from or returns to at `at`: `(address, detail)`.

    `position_at` falls back to the trip-city centroid on an arrival day before
    nominal check-in. When the trip's ground period has addressable lodging that
    is the anchor instead (#350). A lodging-free airport stop uses its arrival
    airport. Otherwise a trip's city describes the trip, not a place to drive
    from (#356). Between stays no later hotel is guessed.
    """
    anchor = itinerary.position_at(at)
    if anchor.source == TRIP_LOCATION:
        lodging = itinerary.addressable_lodging_in_period(at)
        if lodging is not None:
            return lodging.address, lodging.detail
    if (stop := itinerary.airport_stop_at(at)) is not None:
        return f"{stop.airport} airport", None
    if anchor.source == TRIP_LOCATION:
        return None, "trip has no addressable lodging — meeting anchor unresolved"
    return anchor.address, anchor.detail


def build_plan(
    *,
    flight_records: list[dict],
    resolve_airport: Callable[[int], ResolvedAirport | None],
    meeting_blocks: list[DesiredBlock],
    current_blocks: list[ParsedBlock],
    route: RouteFn,
    classification_route: RouteFn | None = None,
    now: datetime,
    schedule: list[dict] | None = None,
    home_address: str | None = None,
    home_airports: frozenset[str] = frozenset(),
    live_origin: str | None = None,
    live_fix: tuple[datetime, float, float] | None = None,
    tripit_flights: list | None = None,
    boarding_present: Callable | None = None,
    lodging_blocks: list[DesiredBlock] | None = None,
    held: list[HeldLeg] | None = None,
    active_index_unavailable: bool = False,
    itinerary: Itinerary | None = None,
    postarrival_meetings: list[PostarrivalMeeting] | None = None,
    adjust_drives: Callable[
        [list[DesiredBlock], list[tuple[datetime, datetime]], list[ParsedBlock], list[HeldLeg]],
        tuple[list[DesiredBlock], list[HeldLeg]],
    ]
    | None = None,
) -> PlanResult:
    """Assemble the combined (airport + meeting + lodging) reconcile plan.

    Pure over inputs. Airport legs are built from the byAir records (airports
    resolved via `resolve_airport`) UNIONED with `tripit_flights` (already-
    normalized TripIt segments, R2) so a flight tracked by either source
    survives; the pre-built `meeting_blocks` and `lodging_blocks` are folded in
    as extra desired blocks so all three diff against the calendar in ONE
    reconcile. Anything left out of that single diff would be orphan-deleted by
    it, which is why `held` carries the meeting and lodging legs those sources
    could not compute: their blocks are kept (#334). `boarding_present` gates
    trivial-leg suppression (V3). `itinerary` is the sweep's one position model
    (#335); without it the engine builds one from these flights.
    """
    normalized = normalize_flights(flight_records, resolve_airport, tripit_flights)
    unreadable = list(normalized.unreadable)
    if active_index_unavailable:
        unreadable.append((_INDEX_UNAVAILABLE, None))
    retained = _unreadable_flight_holds(unreadable, current_blocks)
    if itinerary is None:
        itinerary = itinerary_for(
            merge_flights(normalized.flights),
            schedule,
            home_address=home_address,
            home_airports=home_airports,
            unplaced=normalized.unplaced,
        )

    gps_seams: dict[tuple[str, str], str] = {}
    existing_seams = {
        (block.identity, block.kind, block.gps_seam) for block in current_blocks if block.gps_seam
    }

    def left_terminal(earlier: MergedFlight, later: MergedFlight) -> bool:
        arrival = earlier.effective_arr
        if (
            earlier.arr_airport != later.dep_airport
            or earlier.status != "landed"
            or arrival is None
            or not arrival <= now < later.effective_dep
        ):
            return False
        incoming = canonical_flight_key(earlier)
        outgoing = canonical_flight_key(later)
        seam = f"{incoming}|{outgoing}"
        keys = ((incoming, "airport_arrival"), (outgoing, "airport_departure"))
        confirmed = any((*key, seam) in existing_seams for key in keys)
        airport = normalized.airport_info.get(later.dep_airport)
        if not confirmed and live_fix is not None and airport is not None:
            captured, lat, lon = live_fix
            if arrival <= captured < later.effective_dep:
                _on_path("flight-assist")
                from phase_markers import at_departure_airport

                confirmed = (
                    at_departure_airport(
                        origin_lat=lat, origin_lon=lon, dep_lat=airport.lat, dep_lon=airport.lon
                    )
                    is False
                )
        if confirmed:
            gps_seams.update((key, seam) for key in keys)
        return confirmed

    def adjust_and_mark(blocks, arrival_guards, current, held_legs):
        if adjust_drives is not None:
            blocks, charging_holds = adjust_drives(blocks, arrival_guards, current, held_legs)
        else:
            charging_holds = []
        return [
            replace(block, gps_seam=gps_seams[(block.identity, block.kind)])
            if (block.identity, block.kind) in gps_seams
            else block
            for block in blocks
        ], charging_holds

    result = build_reconcile_plan(
        flights=normalized.flights,
        airport_info=normalized.airport_info,
        current_blocks=current_blocks,
        route=route,
        classification_route=classification_route,
        schedule=schedule,
        home_address=home_address,
        home_airports=home_airports,
        itinerary=itinerary,
        now=now,
        live_origin=live_origin,
        left_terminal=left_terminal,
        boarding_present=boarding_present,
        extra_desired=meeting_blocks + list(lodging_blocks or []),
        extra_held=list(held or []) + retained,
        postarrival_meetings=postarrival_meetings,
        adjust_drives=adjust_and_mark,
    )
    plan = replace(
        result.plan,
        creates=tuple(
            c
            for c in result.plan.creates
            if not _covered_by_retained(c.desired.identity, c.desired.kind, retained)
        ),
    )
    return PlanResult(
        plan=plan,
        skipped=normalized.skipped + result.skipped,
        held=result.held,
        origin_sources=result.origin_sources,
    )


_FLIGHT_STATE_RECOVERY = (
    "Wait for the next sync-tripit sync. If the state remains stale, follow "
    "'Diagnose a failed precheck run' in skills/sync-tripit/SKILL.md."
)
_INDEX_UNAVAILABLE = (
    f"active-flights.json is missing or has an unsupported version. {_FLIGHT_STATE_RECOVERY}"
)
_CONFIG_RECOVERY = (
    "Have the Flight Assist owner check config.json permissions or restore a known-good "
    "compatible config. If a newer version wrote it, upgrade the co-shipped Travel plugin."
)


_AIRPORT_KINDS = frozenset({"airport_departure", "airport_arrival", "airport_transfer"})


def _scheduled_departure(record: dict) -> datetime | None:
    """A byAir record's scheduled departure in UTC, None when it has none."""
    return _instant(record.get("scheduled_dep_time"))


def _flight_departures(identity: str) -> list[datetime] | None:
    """The scheduled departures an airport block's identity is keyed on
    (`block_codec.canonical_flight_key`, one per flight), None when unreadable."""
    departures = []
    for part in identity.split("|"):
        try:
            departures.append(
                datetime.strptime(part.rsplit("-", 1)[-1], "%Y%m%dT%H%MZ").replace(tzinfo=UTC)
            )
        except ValueError:
            return None
    return departures


def _unreadable_flight_holds(
    unreadable: list[tuple[str, datetime | None]], current: list[ParsedBlock]
) -> list[HeldLeg]:
    """Hold the airport blocks a byAir record this sweep could not read may own.

    Left out of the desired set, the record's legs would read as orphans and
    their blocks be deleted on a malformed upstream answer. A block is held when
    one of its flights departs within the merge tolerance of an unreadable
    record's scheduled departure; a record with no readable departure holds
    every airport block. A held airport block that a readable source (TripIt)
    still plans is updated as usual: holding only stops the orphan delete."""
    if not unreadable:
        return []
    blind = [why for why, when in unreadable if when is None]
    held: list[HeldLeg] = []
    for block in current:
        if block.identity is None or block.kind not in _AIRPORT_KINDS:
            continue
        departures = _flight_departures(block.identity)
        if blind or departures is None:
            reason = blind[0] if blind else unreadable[0][0]
        else:
            near = [
                why
                for why, when in unreadable
                if when is not None
                and any(abs(dep - when) <= DEFAULT_IDENTITY_TOLERANCE for dep in departures)
            ]
            if not near:
                continue
            reason = near[0]
        held.append(
            HeldLeg(
                identity=block.identity,
                kind=block.kind,
                summary=f"Drive: {block.origin or '?'} → {block.destination or '?'}",
                when=block.end or block.anchor,
                reason=f"byAir {reason}",
                announce=False,
                not_before=block.start
                or (
                    block.anchor if block.kind in {"airport_arrival", "airport_transfer"} else None
                ),
            )
        )
    return held


def _covered_by_retained(identity: str, kind: str, held: list[HeldLeg]) -> bool:
    """Whether a held airport block already stands for a leg about to be
    created: same kind, and each flight in its identity the same route
    departing within the merge tolerance. TripIt's copy of a flight whose byAir
    record is unreadable keeps its place in the chain, so connections still
    read right, but writes nothing beside the block keyed on byAir's time."""
    parts = identity.split("|")
    for leg in held:
        theirs = leg.identity.split("|")
        if leg.kind == kind and len(theirs) == len(parts):
            if all(_same_flight_key(a, b) for a, b in zip(parts, theirs, strict=True)):
                return True
    return False


def _same_flight_key(a: str, b: str) -> bool:
    ours, theirs = _flight_departures(a), _flight_departures(b)
    return (
        a.rpartition("-")[0] == b.rpartition("-")[0]
        and bool(ours)
        and bool(theirs)
        and abs(ours[0] - theirs[0]) <= DEFAULT_IDENTITY_TOLERANCE
    )


# --- real-client wiring (I/O) -----------------------------------------------


def _on_path(name: str) -> None:
    skill = Path(__file__).absolute().parent
    prefix = skill.name.removesuffix("drive-engine")
    if prefix not in ("", "tessl__", "acr__jbaruch__nanoclaw-travel__"):
        raise ImportError("Unrecognized Travel skill installation")
    target = skill.parent / f"{prefix}{name}"
    if not target.is_dir():
        raise ImportError(f"Install {name} alongside drive-engine in the same channel")
    if str(target) not in sys.path:
        sys.path.insert(0, str(target))


class _EVVehicles:
    """Share lazy vehicle selection between route admission and charging."""

    def __init__(self, preferences, now):
        self.preferences = preferences
        self.now = now
        self.resolved: dict[str | None, str | None] = {}

    @cached_property
    def provider(self):
        from tesla_planning import TeslaPlanning

        return TeslaPlanning(now=self.now, configured=self.preferences is not None)

    def selector(self, identity: str) -> tuple[bool, str | None]:
        if (preferences := self.preferences) is None:
            return True, None
        driver = preferences["event_drivers"].get(identity)
        event_vehicle = preferences["event_vehicles"].get(identity)
        person_vehicle = preferences["person_vehicles"].get(driver)
        if (event_vehicle and person_vehicle and event_vehicle != person_vehicle) or (
            driver and not person_vehicle and not event_vehicle
        ):
            return False, None
        return True, event_vehicle or person_vehicle or preferences["default_vehicle"]

    def vehicle(self, selector: str | None) -> str | None:
        if selector not in self.resolved:
            self.resolved[selector] = self.provider.vehicle(selector)
        return self.resolved[selector]

    def needs_live_route(self, identity: str, start: datetime) -> bool:
        from ev_charging import FORECAST_HORIZON

        if start > self.now + FORECAST_HORIZON:
            return False
        valid, selector = self.selector(identity)
        return valid and self.vehicle(selector) is not None


def _ev_adjuster(config, route, distances, now, busy_windows=(), vehicles=None):
    """One read-only Tesla adapter for this complete sweep, never a state writer."""
    from ev_charging import (
        FORECAST_HORIZON,
        MAX_LEGS,
        DestinationCharge,
        EnergyGap,
        PlanningOptions,
        adjust_charging,
    )

    preferences = config.get("ev_planning")
    vehicles = vehicles if vehicles is not None else _EVVehicles(preferences, now)
    options = PlanningOptions()
    charges = []
    if preferences is not None:
        from ev_preferences import validate_ev_preferences

        validate_ev_preferences(preferences)
        options = PlanningOptions(
            stop_minutes=preferences["stop_minutes"],
            reserve_percent=preferences["reserve_percent"],
            cold_fraction=preferences["cold_allowance_percent"] / 100,
            highway_fraction=preferences["highway_allowance_percent"] / 100,
        )
        charges = [
            DestinationCharge(
                value["vehicle"],
                value["destination"],
                datetime.fromisoformat(value["available_at"].replace("Z", "+00:00")),
                value["energy_kwh"],
            )
            for value in preferences["destination_charges"]
        ]

    def adjust(blocks, windows, current, held=()):
        if not blocks:
            return blocks, []
        provider = vehicles.provider
        selected = {}
        resolved_selectors = {}
        unavailable_keys = set()
        selection_skipped = len(blocks) > MAX_LEGS or busy_windows is None
        for block in () if selection_skipped else blocks:
            if block.end <= now or block.start > now + FORECAST_HORIZON:
                unavailable_keys.add((block.identity, block.kind))
                continue
            valid, selector = vehicles.selector(block.identity)
            if not valid:
                provider.unavailable()
                unavailable_keys.add((block.identity, block.kind))
                continue
            vehicle = vehicles.vehicle(selector)
            if vehicle is not None:
                selected[(block.identity, block.kind)] = vehicle
                resolved_selectors[selector] = vehicle
            else:
                unavailable_keys.add((block.identity, block.kind))

        def distance(block):
            if block.route_key is not None:
                # Use only the route that supplied the airport block's duration.
                # A missing measurement must not trigger a label-based reroute.
                return distances.get(block.route_key)
            key = (block.origin, block.destination)
            if key not in distances:
                route(*key)
            return distances.get(key)

        grounded_charges = []
        for charge in charges:
            if not now <= charge.available_at <= now + FORECAST_HORIZON:
                continue
            # Reuse only identities grounded by actual admitted leg selection.
            # An unrelated/stale charge row causes no new provider read.
            canonical = resolved_selectors.get(charge.vehicle)
            if canonical is None and charge.vehicle in selected.values():
                canonical = charge.vehicle
            if canonical in selected.values():
                grounded_charges.append(replace(charge, vehicle=canonical))

        from block_codec import parse_ev_note

        def possible_vehicle(identity):
            valid, selector = vehicles.selector(identity)
            if not valid:
                return None
            # No extra reads for held selectors. Unknown identity remains possible
            # for every selected car; exact cached canonical aliases may narrow it.
            return resolved_selectors.get(selector) or (
                selector if selector in selected.values() else None
            )

        retained_starts = {}
        for block in current:
            if (
                parse_ev_note(block.description, block.origin, block.destination) is not None
                and block.identity is not None
                and block.kind is not None
                and (block.end is None or block.end > now)
            ):
                key = (block.identity, block.kind)
                start = block.start or now
                retained_starts[key] = min(retained_starts.get(key, start), start)

        gaps = []
        desired_keys = {(block.identity, block.kind) for block in blocks}
        for leg in held:
            # An overlap notice stands for no drive; its meetings' drives are gone.
            if leg.key in desired_keys or leg.kind == OVERLAP_NOTICE_KIND:
                continue
            retained_times = [
                block.start
                for block in current
                if (block.identity, block.kind) == leg.key
                and block.start is not None
                and block.end is not None
                and block.end > now
            ]
            known_starts = [
                *retained_times,
                *([leg.not_before] if leg.not_before is not None else []),
            ]
            earliest = min(known_starts) if known_starts else None
            if leg.when is not None and leg.when < now and not retained_times:
                continue
            horizon_time = earliest if earliest is not None else leg.when
            if horizon_time is not None and horizon_time > now + FORECAST_HORIZON:
                continue
            gaps.append(EnergyGap(earliest, possible_vehicle(leg.identity)))
        # A retained unavailable EV block may begin before its route-only desired
        # start. Its complete native interval must fence new extensions first.
        for block in current:
            key = (block.identity, block.kind)
            if (
                key in unavailable_keys
                and parse_ev_note(block.description, block.origin, block.destination) is not None
                and (block.end is None or block.end > now)
            ):
                horizon_time = block.start or block.anchor
                if horizon_time is None or horizon_time <= now + FORECAST_HORIZON:
                    gaps.append(EnergyGap(block.start, possible_vehicle(block.identity)))

        def unavailable(keys):
            unavailable_keys.update(keys)
            if len(blocks) > MAX_LEGS:
                print(
                    "[drive-engine] EV planning leg limit exceeded. Narrow the planning window "
                    "before EV changes; legacy drive timing retained.",
                    file=sys.stderr,
                )
            elif busy_windows is None:
                print(
                    "[drive-engine] EV protected Calendar windows unavailable. Restore "
                    "the complete event read before EV changes; legacy drive timing retained.",
                    file=sys.stderr,
                )
            else:
                provider.unavailable()

        if busy_windows is None:
            unavailable(frozenset((block.identity, block.kind) for block in blocks))
            adjusted = list(blocks)
        else:
            adjusted = adjust_charging(
                blocks,
                vehicles=selected,
                distance_km=distance,
                estimate=provider.estimate,
                now=now,
                options=options,
                destination_charges=grounded_charges,
                navigation=provider.navigation(),
                protected_windows=[*windows, *busy_windows],
                energy_gaps=gaps,
                retained_starts=retained_starts,
                unavailable=unavailable,
            )
        retained = {
            (block.identity, block.kind)
            for block in current
            if parse_ev_note(block.description, block.origin, block.destination) is not None
            and (block.identity, block.kind) in unavailable_keys
        }
        if retained:
            provider.unavailable()
        held = [
            HeldLeg(
                block.identity,
                block.kind,
                block.summary,
                block.anchor,
                "EV inputs unavailable; retaining the existing owned charging allowance",
                announce=False,
                not_before=min(
                    (
                        item.start
                        for item in current
                        if (item.identity, item.kind) == (block.identity, block.kind)
                        and item.start is not None
                    ),
                    default=block.start,
                ),
            )
            for block in blocks
            if (block.identity, block.kind) in retained
        ]
        stamped = []
        for block in adjusted:
            if (block.identity, block.kind) in retained:
                continue
            key = (block.identity, block.kind)
            vehicle = selected.get(key)
            # Keep the adjuster's block object. Callers pin identity for an
            # unchanged leg; only the alias field is filled in.
            if vehicle and block.vehicle != vehicle:
                object.__setattr__(block, "vehicle", vehicle)
            elif (
                vehicle is None
                and block.vehicle is None
                and (selection_skipped or key in unavailable_keys)
            ):
                # Unavailable inputs must not clear a published alias; only a
                # selection that ran and resolved nothing clears it.
                kept = next(
                    (
                        item.vehicle
                        for item in current
                        if (item.identity, item.kind) == key and item.vehicle
                    ),
                    None,
                )
                if kept:
                    object.__setattr__(block, "vehicle", kept)
            stamped.append(block)
        return stamped, held

    return adjust


def _event_end(event: dict) -> datetime | None:
    end = event.get("end")
    raw = end.get("dateTime") if isinstance(end, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _boarding_block_end_times(calendar, find_events_args, items, byair_calendar_id, now):
    """End instants of boarding blocks on the byAir calendar, for trivial-leg
    suppression (V3 — the presence check lives on the byAir calendar, not primary).

    Returns [] when no byAir calendar is configured or the fetch fails — so a
    trivial leg is NOT suppressed without a confirmed boarding block (R6: never
    suppress the only 'head to the gate' signal silently)."""
    if not byair_calendar_id:
        return []
    from google_calendar_client import GoogleCalendarError

    try:
        raw = calendar.find_events(
            find_events_args(
                calendar_id=byair_calendar_id,
                time_min=(now - timedelta(hours=6)).isoformat(),
                time_max=(now + timedelta(days=21)).isoformat(),
            )
        )
    except (GoogleCalendarError, urllib.error.URLError):
        return []
    ends: list[datetime] = []
    for event in items(raw):
        if not isinstance(event, dict):
            continue
        summary = event.get("summary")
        if isinstance(summary, str) and summary.strip().lower().startswith("boarding"):
            end = _event_end(event)
            if end is not None:
                ends.append(end)
    return ends


def _live_location_fix(now: datetime, max_age_minutes: int) -> tuple[datetime, float, float] | None:
    _on_path("flight-assist")
    from state import read_current_location

    loc = read_current_location()
    if not loc:
        return None
    try:
        when = datetime.fromisoformat(str(loc.get("captured_at")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    age = (now - when.astimezone(UTC)).total_seconds() / 60
    if age < 0 or age > max_age_minutes:
        return None
    lat, lng = loc.get("latitude"), loc.get("longitude")
    if isinstance(lat, int | float) and isinstance(lng, int | float):
        return when, lat, lng
    return None


def _group_meeting_adds(legs: list[dict]) -> list[dict]:
    """One entry per meeting (by identity), using its EARLIEST leg anchor — the
    outbound leg's arrival target — so the operator sees "<meeting> at
    <start>". Ordered by that anchor so the enumerated skip list reads
    chronologically (index 1 is the soonest drive)."""
    by_identity: dict[str, dict] = {}
    for leg in legs:
        cur = by_identity.get(leg["identity"])
        if cur is None or leg["anchor"] < cur["anchor"]:
            by_identity[leg["identity"]] = leg
    ordered = sorted(by_identity.values(), key=lambda leg: leg["anchor"])
    result = [{"meeting": leg["meeting"], "when": leg["when"]} for leg in ordered]
    for item, leg in zip(result, ordered, strict=True):
        notes = dict.fromkeys(
            entry["charging"]
            for entry in legs
            if entry["identity"] == leg["identity"] and entry.get("charging")
        )
        if notes:
            item["charging"] = "; ".join(notes)
        if any(e["identity"] == leg["identity"] and e.get("road_trip") for e in legs):
            item["road_trip"] = True
        if leg.get("talk"):
            item["talk"] = leg["talk"]
    return result


def _dedup_material(updates: list[dict]) -> list[dict]:
    """Largest ordinary traffic swing per meeting, with EV scheduling sides separate.

    Departure and arrival changes cannot share a direction or notice. Native
    EV spans retain that distinction; unchanged legacy traffic grouping remains.
    """
    by_identity: dict[tuple[str, str | None], dict] = {}
    for u in updates:
        key = (u["identity"], u.get("timing"))
        cur = by_identity.get(key)
        if cur is None or u["minutes"] > cur["minutes"]:
            by_identity[key] = u
    ordered = sorted(by_identity.values(), key=lambda u: u["anchor"])
    result = [
        {
            "meeting": u["meeting"],
            "minutes": u["minutes"],
            "direction": u["direction"],
            "when": u["when"],
        }
        for u in ordered
    ]
    for item, update in zip(result, ordered, strict=True):
        if update.get("timing"):
            item["timing"] = update["timing"]
        if update.get("talk"):
            item["talk"] = update["talk"]
        notes = dict.fromkeys(
            entry["charging"]
            for entry in updates
            if entry["identity"] == update["identity"]
            and entry.get("timing") == update.get("timing")
            and entry.get("charging")
        )
        if notes:
            item["charging"] = "; ".join(notes)
    return result


_ROAD_TRIP_NOTE = "no flight or train in TripIt, so I assumed you drive"


def _prep_suffix(item: dict) -> str:
    """` (Prep; talk at 13:00)` for a drive arriving at its talk-prep Prep hold (#381)."""
    return f" (Prep; talk at {item['talk']})" if item.get("talk") else ""


def render_notification(
    material_updates: list[dict],
    added_meeting_drives: list[dict],
    drive_or_fly_questions: list[str] | None = None,
    unplanned: list[str] | None = None,
) -> str | None:
    """Render the operator notice deterministically from the sweep's structured
    material — the fixed one-liners the wake agent used to compose by hand (#187).

    Returns None when there is nothing to say (both lists empty), matching the
    sweep's own wake gate. Building the message here instead of in the Haiku wake
    removes the cross-wake escalation vector root-caused in #187: a resumed
    weak-model session can no longer treat its own earlier (hallucinated) alarms as
    fact and ratchet them, because the notice is fixed text the agent relays
    verbatim, not a prompt it reasons over.

    `material_updates` are the projected `{meeting, minutes, direction, when}`
    dicts and `added_meeting_drives` the projected `{meeting, when}` dicts — both
    already grouped and ordered by `build_sweep_payload`. Optional `timing` is
    `departure` or `arrival` for EV spans. `direction` says sooner/later for that
    scheduling side; absent timing preserves ordinary traffic departure wording.

    An entry with `talk` is a drive that arrives at the talk's talk-prep Prep
    hold (#381): its `when` is the Prep start, so the line adds
    ` (Prep; talk at HH:MM)` rather than reading as if the talk moved.

    `drive_or_fly_questions` are the already-composed questions
    `lodging_source.build_question` produced for flight-less trips whose drive
    time is ambiguous. They are appended verbatim for the same reason the rest
    of this notice is fixed text: the wake agent relays, it does not compose.
    `unplanned` are the already-composed lines for drives the engine has failed
    to plan for an hour and that have no block (#334), appended the same way."""
    lines: list[str] = []
    for u in material_updates:
        if u.get("timing") == "arrival":
            lines.append(
                f"Drive: arrive {u['minutes']} min {u['direction']} on the return "
                f"from {u['meeting']} (departure {u['when']})"
            )
        else:
            lines.append(
                f"Traffic: leave {u['minutes']} min {u['direction']} "
                f"for your {u['meeting']} at {u['when']}{_prep_suffix(u)}"
            )
        if u.get("charging"):
            lines[-1] += f" — {u['charging']}"
    if len(added_meeting_drives) == 1:
        d = added_meeting_drives[0]
        lines.append(
            f"Added a drive for {d['meeting']} at {d['when']}{_prep_suffix(d)} — "
            + (
                f"{_ROAD_TRIP_NOTE}; reply 'skip' if you're not driving to it."
                if d.get("road_trip")
                else "reply 'skip' if you're not driving to it."
            )
        )
        if d.get("charging"):
            lines[-1] += f" {d['charging']}."
    elif added_meeting_drives:
        lines.append(
            "Added drives — reply 'skip 1', 'skip 2', or e.g. 'skip 1 and 2' "
            "for any you're not driving to:"
        )
        for i, d in enumerate(added_meeting_drives, start=1):
            lines.append(f"{i}. {d['meeting']} at {d['when']}{_prep_suffix(d)}")
            if d.get("road_trip"):
                lines[-1] += f" ({_ROAD_TRIP_NOTE})"
            if d.get("charging"):
                lines[-1] += f" — {d['charging']}"
    lines.extend(drive_or_fly_questions or [])
    lines.extend(unplanned or [])
    return "\n".join(lines) if lines else None


def build_sweep_payload(
    applied,
    skipped: list[str],
    drive_or_fly_questions: list[str] | None = None,
    unplanned: list[str] | None = None,
) -> dict:
    """Assemble the sweep's stdout payload from an ApplyResult.

    `wake_agent` is always False: the sweep never wakes an agent. The host
    delivers `data.message` verbatim off that branch (#285).

    A notice is emitted ONLY when the operator has something to act on: a new
    MEETING drive (which they can skip), a MATERIAL drive-time change (leave
    earlier / later), a drive-or-fly question about a flight-less trip, or a
    drive the engine has failed to plan for an hour that has no block (#334).
    Removes, airport-drive adds, lodging-drive adds, and routine
    sub-threshold re-times all apply SILENTLY — no message, so the host stays
    quiet (the noise this gating exists to kill). `applied` is a
    `calendar_apply.ApplyResult`.

    A lodging drive is silent for the same reason an airport drive is: it is not
    skippable. Getting to the trip is the trip.

    `data.message` is the deterministically rendered operator notice (#187). The
    host delivers it verbatim off the no-wake branch (#285), so no model sees the
    string and none can rewrite it. The key is always present; its value is the
    notice string when there is something to say, and `None` otherwise.

    The operator's `skip` / `drive` / `fly` replies are inbound-triggered and
    wake normally; only this cadence path is silent."""
    added = _group_meeting_adds(applied.added_meeting_legs)
    material = _dedup_material(applied.material_updates)
    questions = list(drive_or_fly_questions or [])
    unplanned_lines = list(unplanned or [])
    return {
        # Never wake for a notice: the host sends `data.message` verbatim
        # off the `wake_agent: false` branch (#285). A sweep with nothing
        # to say emits `message: None` and the host stays silent, which
        # is the same outcome the old wake gate produced.
        "wake_agent": False,
        "data": {
            "applied": {
                "created": applied.created,
                "updated": applied.updated,
                "deleted": applied.deleted,
            },
            "added_meeting_drives": added,
            "material_updates": material,
            "drive_or_fly_questions": questions,
            "unplanned": unplanned_lines,
            "message": render_notification(material, added, questions, unplanned_lines),
            "deferred": applied.deferred,
            "skipped": len(skipped) + len(applied.skipped_creations),
            "skipped_creations": list(applied.skipped_creations),
            "errors": len(applied.errors),
        },
    }


def build_shadow_payload(plan: ReconcilePlan, skipped: list[str]) -> dict:
    """Assemble the stdout payload for a shadow sweep — planned, never applied.

    Never wakes: a dry run changed nothing, so there is nothing for the operator
    to act on. `data.shadow` marks the payload so a reader can't mistake a
    rendered plan for applied work, and `planned` carries `shadow.plan_counts`
    (the #156 R4 acceptance surface — "the delete-diff matches the counted
    garbage") rather than the `applied` counts a live sweep reports."""
    return {
        "wake_agent": False,
        "data": {
            "shadow": True,
            "planned": plan_counts(plan),
            "skipped": len(skipped),
        },
    }


def _shadow_mode() -> bool:
    """True when `DRIVE_ENGINE_SHADOW` asks the sweep to plan and write nothing.

    Off unless explicitly set to a truthy value, so the scheduled sweep applies
    as normal; an operator opts a single run in from the shell (#156 R4, #183).
    """
    return os.environ.get(_SHADOW_ENV, "").strip().lower() in _ENV_TRUTHY


def _apply_budget_seconds() -> float | None:
    """The scheduled write budget, or None for an explicit repair run."""
    if os.environ.get(_UNBOUNDED_APPLY_ENV, "").strip().lower() in _ENV_TRUTHY:
        return None
    return _APPLY_PHASE_BUDGET_SECONDS


def finish_sweep(
    plan: ReconcilePlan,
    skipped: list[str],
    *,
    calendar,
    apply: Callable = apply_plan,
    drive_or_fly_questions: list[str] | None = None,
    held: tuple[HeldLeg, ...] = (),
    current_blocks: list[ParsedBlock] | None = None,
    display_zone: str | None = None,
    now: datetime | None = None,
    rate_limited_pairs: frozenset[tuple[str, str]] | set[tuple[str, str]] = frozenset(),
) -> dict:
    """Shadow-render or apply the plan, and return the sweep's stdout payload.

    The shadow-vs-live decision and the write itself, split out of `_run_sweep`
    so the safety contract is unit-testable without the live I/O clients (#183,
    the same seam #172 cut for `build_sweep_payload`). `apply` is injected for
    that: a test asserts a shadow run never calls it.

    SHADOW: renders to STDERR — stdout carries the JSON payload the scheduler
    parses, so writing the diff there would corrupt the contract — and returns
    BEFORE `apply` is called, so a shadow run cannot touch the calendar.

    LIVE: gives scheduled apply a fixed write-phase budget, independent of plan
    duration, and defers the remainder to the next idempotent sweep. An explicit
    `DRIVE_ENGINE_UNBOUNDED_APPLY=1` repair run passes no write budget and drains
    the complete plan. Per-call network timeouts remain active in both modes.

    `now` is the sweep's own cycle clock, passed through so the operator-alert
    horizon is measured against the same instant the plan was built from rather
    than a second clock read at write time — the "which `now` did the caller
    pass" scatter #154 was root-caused to. Omitted, `apply_plan` reads the real
    clock.

    `held` and `current_blocks` feed the unplanned-drive notices (#334). They
    are chosen, and their state recorded, only on the LIVE path, after the
    shadow return: a dry run must not mark a notice sent that it never sent.

    `rate_limited_pairs` (routes the router answered 429 this sweep, #435) hold back
    notices for their drives still far off and name the real cause in the ones that go out."""
    if _shadow_mode():
        print(render_plan(plan), file=sys.stderr)
        for line in skipped:
            print(f"[drive-engine] skip: {line}", file=sys.stderr)
        return build_shadow_payload(plan, skipped)

    applied = apply(
        plan,
        calendar=calendar,
        calendar_id="primary",
        budget_seconds=_apply_budget_seconds(),
        now=now,
    )

    for line in skipped:
        print(f"[drive-engine] skip: {line}", file=sys.stderr)
    for line in applied.errors:
        print(f"[drive-engine] error: {line}", file=sys.stderr)

    now = now or datetime.now(UTC)
    # A 429 heals by itself: the next sweep retries, so only a drive that is
    # close is worth a message. Other faults, and routes that failed otherwise,
    # keep their notice.
    soon = now + _RATE_LIMIT_NOTICE_WINDOW
    held = tuple(
        leg
        for leg in held
        if leg.route not in rate_limited_pairs or (leg.when is not None and leg.when <= soon)
    )
    unplanned = _unplanned_notices(held, current_blocks or [], now=now)
    lines = [
        _unplanned_line(leg, display_zone, leg.route in rate_limited_pairs) for leg in unplanned
    ]
    return build_sweep_payload(applied, skipped, drive_or_fly_questions, lines)


class _AirportCtx(Protocol):
    """The byAir airport facts `airport_context` yields — the shape
    `_resolve_one_airport` reads. A Protocol (not the concrete `AirportContext`)
    so the policy stays importable without the flight-assist path and testable
    with a plain stand-in. Read-only members so the frozen `AirportContext`
    dataclass satisfies it."""

    @property
    def code(self) -> str | None: ...
    @property
    def flag(self) -> str | None: ...
    @property
    def delay_index(self) -> str | None: ...
    @property
    def timezone(self) -> str | None: ...
    @property
    def lat(self) -> float | None: ...
    @property
    def lon(self) -> float | None: ...


class AirportUnresolved(Exception):
    """A first-seen (uncached) airport could not be resolved to a usable IATA.

    Raised when byAir was unavailable OR returned a context with no IATA code, and
    no cached static facts exist to fall back on. Propagates to `main`'s
    fail-closed boundary so the WHOLE sweep skips cleanly rather than building a
    PARTIAL plan (#211 review). A dropped flight's airport leg would be absent from
    `desired`, and `reconcile.plan_reconcile` deletes any unified block with no
    matching desired leg as an orphan — so an unresolvable airport during a cache
    miss would delete live drive blocks. This is the "no partial plan" invariant
    #172 guarded with the old plan budget; failing closed preserves it without a
    wall-clock deadline. When static facts ARE cached, no failure raises — it
    degrades to the cached facts (no live delay), which is strictly safe."""


def _resolved_from_static(static: StaticAirport) -> ResolvedAirport:
    """A `ResolvedAirport` carrying only the cached immutable facts — no live
    `delay.index`. The safe fallback whenever a live byAir fetch can't improve on
    what the cross-sweep cache already holds."""
    return ResolvedAirport(
        iata=static.iata,
        flag=static.flag,
        delay_index=None,
        timezone=static.timezone,
        lat=static.lat,
        lon=static.lon,
    )


def _resolve_one_airport(
    *,
    static: StaticAirport | None,
    want_delay: bool,
    fetch: Callable[[], _AirportCtx | None],
) -> tuple[ResolvedAirport, StaticAirport | None]:
    """Pure resolution policy for one airport (#211). Returns
    `(resolved, new_static)`:

    - `resolved` is always a valid-IATA `ResolvedAirport` — the policy never
      returns a code-less one. When no usable live IATA is available (byAir failed
      OR returned a context with `code is None`), it degrades to cached static
      facts if present, else raises `AirportUnresolved` (fail closed — never a
      partial plan that would orphan-delete a block).
    - `new_static` is a `StaticAirport` the caller should persist when this call
      learned a fresh real IATA (differing from `static`), else None.

    A warm static hit that needs no delay and carries coordinates is served with
    ZERO fetches. A hit without coordinates (a version-1 cache entry, #334) is
    refetched so the airport can be routed by them. Otherwise `fetch()` performs
    the byAir round trip (returning None on failure); the live `delay.index` is
    carried only when `want_delay`, and never persisted (it is not static)."""
    if static is not None and not want_delay and static.has_coordinates:
        return _resolved_from_static(static), None
    ctx = fetch()
    if ctx is None or ctx.code is None:
        # No usable live IATA — byAir failed, OR returned a code-less context.
        # Degrade to cached static facts if we have them (safe: airport still
        # fully resolved from cache, only the live delay nudge lost); with no
        # cache, fail the whole sweep closed rather than drop the flight.
        if static is not None:
            return _resolved_from_static(static), None
        raise AirportUnresolved("no usable IATA resolving a first-seen airport")
    lat, lon = ctx.lat, ctx.lon
    if (lat is None or lon is None) and static is not None and static.iata == ctx.code:
        # A refresh without a full coordinate pair keeps the cached one for the
        # same airport rather than downgrading it to routing by name.
        lat, lon = static.lat, static.lon
    resolved = ResolvedAirport(
        iata=ctx.code,
        flag=ctx.flag,
        delay_index=ctx.delay_index if want_delay else None,
        timezone=ctx.timezone,
        lat=lat,
        lon=lon,
    )
    fresh = StaticAirport(iata=ctx.code, flag=ctx.flag, timezone=ctx.timezone, lat=lat, lon=lon)
    new_static = fresh if static != fresh else None
    return resolved, new_static


def _make_airport_resolver(
    *,
    static_facts: dict[int, StaticAirport],
    near_term_dep_ids: set[int],
    fetch_ctx: Callable[[int], _AirportCtx | None],
) -> tuple[Callable[[int], ResolvedAirport], Callable[[], bool]]:
    """Build the sweep's memoizing airport resolver + a dirty-flag reader (#211).

    Returns `(resolve, dirty)`: `resolve(airport_id)` yields a valid-IATA
    `ResolvedAirport`, or raises `AirportUnresolved` to fail the sweep closed when
    a cache-miss airport has no usable live IATA and no cached fallback; `dirty()`
    reports whether any call learned a fresh static fact worth persisting.

    The per-sweep memo is keyed by `airport_id` ALONE, which is sufficient:
    `want_delay` is a pure function of the key (`airport_id in near_term_dep_ids`,
    a set fixed for the whole sweep), so it is identical on every call for a given
    airport. A cache hit therefore always carries the correct delay treatment — a
    near-term departure's live nudge can never be skipped by a hit seeded from an
    earlier arrival-side resolution of the same airport, since that earlier call
    saw the same `want_delay`. `fetch_ctx` owns the network + exception handling
    so the policy (`_resolve_one_airport`) stays pure; a repeated (origin) airport
    costs one byAir round trip, not one per leg."""
    memo: dict[int, ResolvedAirport] = {}
    dirty = False

    def resolve(airport_id: int) -> ResolvedAirport:
        nonlocal dirty
        if airport_id in memo:
            return memo[airport_id]
        resolved, new_static = _resolve_one_airport(
            static=static_facts.get(airport_id),
            want_delay=airport_id in near_term_dep_ids,
            fetch=lambda: fetch_ctx(airport_id),
        )
        if new_static is not None:
            static_facts[airport_id] = new_static
            dirty = True
        memo[airport_id] = resolved
        return resolved

    return resolve, lambda: dirty


def _near_term_departure_airport_ids(records: list[dict], now: datetime) -> set[int]:
    """Departure airport ids of byAir flights leaving within
    `_DELAY_FRESHNESS_WINDOW` of `now`.

    Only these airports get a live `delay.index` refresh from byAir; every other
    airport resolves from the static-facts cache with no network call. A flight
    already departed, or one whose `scheduled_dep_time` is missing or unparseable,
    contributes nothing — a past flight needs no drive, so its congestion nudge is
    moot (#211)."""
    ids: set[int] = set()
    horizon = now + _DELAY_FRESHNESS_WINDOW
    for record in records:
        dep_id = record.get("dep_airport_id")
        raw = record.get("scheduled_dep_time")
        if not isinstance(dep_id, int) or not isinstance(raw, str):
            continue
        try:
            dep = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dep.tzinfo is None:
            continue
        if now <= dep <= horizon:
            ids.add(dep_id)
    return ids


def _latest_itinerary_instant(records: list[dict], tripit_flights: list) -> datetime | None:
    """The latest flight instant across both sources (tz-aware UTC), or None.

    Desired airport legs are anchored to flight times with NO future bound, so the
    current-blocks fetch must reach at least this far to see — and dedupe /
    orphan-delete — every far-future block. A fetch that stopped short left legs
    beyond it desired-but-never-matched, so each sweep created a fresh block and
    never drained the pile (the far-future duplicate storm). byAir records carry
    RFC3339 ISO strings with an explicit offset; TripIt flights carry
    already-parsed UTC datetimes. Arrival wins over departure (a drive-home leg
    sits after landing); a flight contributes nothing when neither instant is
    available. A tz-naive byAir time is malformed state (an offset is required)
    and is skipped, never coerced — the same rule as
    `_near_term_departure_airport_ids`, so corrupted data can't silently stretch
    the fetch horizon.
    """
    instants: list[datetime] = []
    for flight in tripit_flights:
        inst = getattr(flight, "scheduled_arr", None) or getattr(flight, "scheduled_dep", None)
        if isinstance(inst, datetime):
            instants.append(inst.astimezone(UTC))
    for record in records:
        raw = record.get("scheduled_arr_time") or record.get("scheduled_dep_time")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            inst = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if inst.tzinfo is None:
            continue
        instants.append(inst.astimezone(UTC))
    return max(instants) if instants else None


def _persist_static_facts_best_effort(static_facts: dict[int, StaticAirport]) -> None:
    """Persist the airport-facts cache, swallowing write errors (#211 review).

    The cache is a latency-only hint — a failed write must NEVER abort an
    otherwise-valid sweep. This runs before the apply phase, so letting an OSError
    (disk full, permission, read-only mount) propagate to `main`'s fail-closed
    catch would skip applying a good plan over a broken hint. Log to stderr (fail
    visibly) and continue; a later sweep re-persists."""
    try:
        store_static_facts(static_facts)
    except OSError as exc:
        print(
            f"[drive-engine] could not persist airport-facts cache ({exc}); "
            "continuing — it is a latency hint, retried next sweep",
            file=sys.stderr,
        )


def _trip_presence(
    driving: list, meetings: list, *, route: RouteFn, itinerary: Itinerary | None = None
) -> dict[str, TripPresence]:
    """Where the operator sleeps for each meeting on a trip they drive to.

    Keyed by meeting id, for `meeting_desired_blocks`. First / last are decided
    per trip over that trip's own meetings, ordered by start — those are the two
    events where a home endpoint is real rather than a stale anchor (#242).

    Membership is `lodging_source.meetings_on_trip`, which needs the router: an
    event belongs to a trip by being reachable from its lodging, not merely by
    falling on its dates (#243 review).

    Two overlapping trips can both reach one meeting. The nearer lodging takes
    it — that is where the operator would set off from — and an exact tie is
    declined rather than broken by iteration order, which would make the chosen
    lodging and the first/last flags depend on trip ordering (#245 review).
    """
    if not driving:
        return {}
    attendance_overrides = {
        id(meeting)
        for meeting in meetings
        if itinerary is not None
        and any(
            at is not None and itinerary.position_at(at).source == "attendance"
            for at in (meeting.start, meeting.end)
        )
    }
    # These meetings can still affect first/last flags for other meetings.
    # Skip reachability only when attendance overrides the entire result.
    if len(attendance_overrides) == len(meetings):
        return {}

    claims: dict[str, list[tuple[timedelta, object]]] = {}
    for trip in driving:
        for meeting_id, drive in meetings_on_trip(trip, meetings, route=route).items():
            claims.setdefault(meeting_id, []).append((drive, trip))

    owner: dict[str, object] = {}
    for meeting_id, candidates in claims.items():
        # Sort on the drive alone: the trips themselves are not orderable, and a
        # stable sort keeps equal drives adjacent for the tie check below.
        candidates.sort(key=lambda candidate: candidate[0])
        if len(candidates) == 1 or candidates[0][0] < candidates[1][0]:
            owner[meeting_id] = candidates[0][1]

    presence: dict[str, TripPresence] = {}
    for trip in driving:
        on_trip = sorted(
            (meeting for meeting in meetings if owner.get(meeting.meeting_id) is trip),
            key=lambda meeting: meeting.start,
        )
        for index, meeting in enumerate(on_trip):
            if id(meeting) in attendance_overrides:
                continue
            presence[meeting.meeting_id] = TripPresence(
                lodging=trip.address,
                is_first=index == 0,
                is_last=index == len(on_trip) - 1,
            )
    return presence


def _plan_lodging_legs(
    *,
    schedule: list[dict] | None,
    home: str | None,
    route: RouteFn,
    now: datetime,
    meeting_blocks: list[DesiredBlock],
    verdicts: dict | None = None,
    admission: RouteAdmission | None = None,
    classification: Mapping[DriveTrip, timedelta | None] | None = None,
    pending_verdicts: list[TripPlan] | None = None,
    classification_route: RouteFn | None = None,
) -> tuple[list[DesiredBlock], list[str], list[str], list[DesiredBlock], list[HeldLeg]]:
    """Plan the getting-there legs of every flight-less trip. The I/O half.

    Returns `(blocks, skipped, questions, kept_meeting_blocks, held)`, `held`
    the legs that exist but could not be computed this sweep (#334).
    `lodging_source` decides; this function supplies it the stored verdicts and
    writes back what it decided, or stages the writes until the sweep knows it
    has a complete plan.

    `kept_meeting_blocks` is the meeting side minus every local drive an outer
    leg absorbed — the hotel→venue drive the operator never makes because the
    outbound went straight to the venue. Reconciling both would plan two drives
    for one journey and leave the absorbed one on the calendar forever.
    """
    trips = find_drive_trips(schedule, now=now, window=SWEEP_WINDOW)
    if not trips:
        if pending_verdicts is None:
            _persist_lodging_verdicts([], now=now)
        return [], [], [], meeting_blocks, []

    if verdicts is None:
        verdicts = load_verdicts(now)
    blocks, skipped, plans, held = lodging_desired_blocks(
        trips,
        route=route,
        classification_route=classification_route,
        home_address=home,
        verdicts=verdicts,
        contexts=context_from_blocks(trips, meeting_blocks),
        now=now,
        admission=admission,
        classification=classification,
    )

    if pending_verdicts is None:
        _persist_lodging_verdicts(plans, now=now)
    else:
        pending_verdicts.extend(plans)
    questions = [plan.ask for plan in plans if plan.ask is not None]
    absorbed: set[tuple[str, str]] = set()
    for plan in plans:
        absorbed.update(plan.subsumed)

    deferred = {leg.key for leg in held}
    kept = [
        block
        for block in meeting_blocks
        if (block.identity, block.kind) not in absorbed
        and (block.identity, block.kind) not in deferred
    ]
    for identity, kind in sorted(absorbed):
        skipped.append(f"meeting {identity} {kind}: absorbed into the trip's own drive")
    return blocks, skipped, questions, kept, held


def _persist_lodging_verdicts(plans: list[TripPlan], *, now: datetime) -> None:
    # Keep pruning even on complete sweeps with no trips. Stamp asks as they
    # are handed to the payload so the next sweep does not repeat them (#49).
    prune(now)
    for plan in plans:
        record_drive_time(
            plan.trip.key,
            verdict=plan.verdict,
            drive_seconds=plan.drive_seconds,
            expires=plan.trip.expires,
            now=now,
        )
        if plan.ask is not None:
            mark_asked(plan.trip.key, now=now)


def _calendar_busy_windows(events: list) -> list[tuple[datetime, datetime]] | None:
    """Timed native bounds of events that occupy the operator's time.

    Malformed active bounds remain unknown. An out-of-office entry spans a whole
    trip, and a free or self-declined entry holds no time, so none of them block
    a drive.
    """
    from block_codec import event_bounds
    from scan import self_declined

    windows = []
    for event in events:
        if not isinstance(event, dict):
            return None
        if (
            event.get("status") == "cancelled"
            or event.get("eventType") == "outOfOffice"
            or event.get("transparency") == "transparent"
            or self_declined(event.get("attendees"))
        ):
            continue
        start, end = event.get("start"), event.get("end")
        if (
            isinstance(start, dict)
            and isinstance(end, dict)
            and "date" in start
            and "date" in end
            and "dateTime" not in start
            and "dateTime" not in end
        ):
            continue  # existing meeting policy does not make all-day entries timed windows
        bounds = event_bounds(event)
        if bounds is None:
            return None
        windows.append(bounds)
    return windows


def _run_sweep() -> dict:
    """Run the live unified reconcile and return the stdout payload.

    Wires the real clients, plans, then hands off to `finish_sweep`, which
    APPLIES the plan — or, under `DRIVE_ENGINE_SHADOW`, renders it and writes
    nothing (#183). The write itself lives there, not here.

    The plan phase runs to completion — no deadline (#211). Any exception
    propagates to `main()`'s fail-closed boundary. Split out from `main()` so the
    outer-boundary contract (error payload vs. work payload) is unit-testable
    without the live I/O clients (#172)."""
    _on_path("flight-assist")
    _on_path("travel-core")

    from airport_drive_inputs import airport_context
    from byair_client import ByAirClient, ByAirError
    from calendar_reconcile import _find_events_args, _items
    from conference_attendance import load_attendances
    from fetch_events import CalendarFetcher
    from google_calendar_client import GoogleCalendarClient, GoogleCalendarError
    from home_address import HomeAddressError, read_current_home
    from maps_client import MapsClient
    from operator_tz import read_operator_tz
    from scan import MeetingClass, _is_virtual, _parse_event, scan
    from skip_state import load_active_skips
    from state import (
        MAX_LIVE_ORIGIN_AGE_MINUTES,
        StateError,
        read_active_flights_index_snapshot,
        read_config_snapshot,
        read_flight_state_snapshot,
    )
    from trip_origin import (
        flight_summaries,
        load_travel_schedule,
    )
    from trip_origin import (
        home_airports as read_home_airports,
    )

    now = datetime.now(UTC)
    try:
        config = read_config_snapshot()
        if config is None:
            raise StateError("config.json has an unsupported version")
    except (OSError, StateError) as exc:
        raise StateError(f"{exc}. {_CONFIG_RECOVERY}") from exc
    if "ev_planning" in config:
        from ev_preferences import validate_ev_preferences

        validate_ev_preferences(config["ev_planning"])
    # Home resolution (#162): the flight-assist config may have no home_address
    # key (a fresh cutover never provisioned it), so fall back to the canonical
    # user_profile current_home — the same source the retired drive-planner read.
    # Without this the sweep is DOA: the meeting scan raises on an empty home and
    # takes the whole cycle down.
    home_config = config.get("home_address")
    home = home_config if isinstance(home_config, str) and home_config.strip() else None
    if home is None:
        try:
            home = read_current_home()
        except HomeAddressError:
            home = None  # neither source configured — degrade, see below
    schedule = load_travel_schedule()
    home_airports = read_home_airports()

    raw_maps = MapsClient.from_env(timeout=_SWEEP_MAPS_TIMEOUT_SECONDS, caller="drive-engine")
    maps = _SweepMaps(raw_maps)
    # One memoizing route closure for the whole sweep — meeting legs and airport
    # legs share it, so a repeated (origin, destination) pair costs one provider
    # round trip, not one per leg. Bounded by the maps client's per-call timeout,
    # not a routing deadline (#211).
    route_distances: dict[tuple[str, str], float] = {}
    route_cache: dict[tuple[str, str], timedelta | None] = {}
    from route_cache import load_routes, route_when

    route = make_route(
        maps,
        cache=route_cache,
        distances=route_distances,
        persisted=load_routes(),
        now=now,
    )
    membership_unknown = False

    def flag_missing_classification(pair: tuple[str, str]) -> bool:
        nonlocal membership_unknown
        if pair not in maps.quota_unknown_pairs:
            return False
        membership_unknown = True
        return True

    def classification_route_at(
        origin: str, destination: str, starts: datetime | None, arrives: datetime | None
    ) -> timedelta | None:
        drive = route_when(route, origin, destination, starts=starts, arrives=arrives)
        if drive is None:
            flag_missing_classification((origin, destination))
        return drive

    # Callers with a drive time still reach the live path through `.at` (#437).
    classification_route = _Router(classification_route_at)

    # --- flight sources: byAir records + TripIt segments (R2 union) ---
    records = []
    try:
        active_ids = read_active_flights_index_snapshot()
        for fid in active_ids or ():
            record = read_flight_state_snapshot(fid)
            if record is None:
                raise StateError(
                    f"Active flight {fid}: flight-{fid}.json is missing or unsupported"
                )
            records.append(record)
    except (OSError, StateError) as exc:
        raise StateError(f"{exc}. {_FLIGHT_STATE_RECOVERY}") from exc
    tripit_flights = flights_from_schedule(schedule)

    # Known flight designators from the whole itinerary (both sources) — the
    # identity mask (R5) that keeps flight events out of the meeting scan.
    known_codes = known_flight_codes(
        [r.get("code") for r in records] + [f.code for f in tripit_flights]
    )
    for summary in flight_summaries(schedule):
        known_codes |= flight_codes(summary)

    # --- airport facts ---
    # Static facts (IATA / flag / IANA tz) are immutable, so a warm sweep serves
    # them from the persisted cross-sweep cache with no byAir call — this is what
    # cut the ~7.6s ByAir cost that froze the calendar (#211). A byAir round trip
    # happens only on a cache MISS (first-seen airport) or to refresh the live
    # `delay.index` of a near-term DEPARTURE airport, where the nudge still moves
    # the block. `delay.index` is never persisted (it is live).
    byair = ByAirClient.from_env(timeout=_SWEEP_BYAIR_TIMEOUT_SECONDS)
    static_facts = load_static_facts()
    near_term_dep_ids = _near_term_departure_airport_ids(records, now)

    def fetch_ctx(airport_id: int) -> _AirportCtx | None:
        # Network + exception handling lives here so the resolver policy stays
        # pure and testable. A byAir failure (timeout / not_found) resolves to
        # None → the policy degrades to cached static facts when it has them, or
        # raises `AirportUnresolved` to fail the whole sweep closed (never a
        # partial plan — a dropped flight's block would be orphan-deleted).
        try:
            return airport_context(byair.get_airport(airport_id))
        except (ByAirError, urllib.error.URLError) as exc:
            # Fail visibly: a one-line diagnostic so an operator can tell a
            # transient byAir outage / timeout from a genuinely unknown airport
            # id, without changing the degrade-or-fail-closed behaviour above.
            print(
                f"[drive-engine] byAir get_airport({airport_id}) failed ({exc})",
                file=sys.stderr,
            )
            return None

    resolve_airport, static_facts_dirty = _make_airport_resolver(
        static_facts=static_facts,
        near_term_dep_ids=near_term_dep_ids,
        fetch_ctx=fetch_ctx,
    )

    # --- the sweep's one itinerary (#335) ---
    # Every position question this sweep asks — the meeting anchors, the
    # airport legs — reads the same timeline, built from the schedule AND the
    # merged byAir ∪ TripIt flights, so a flight byAir alone tracks still
    # moves the operator. Airports resolve first: the itinerary needs their
    # IATA codes to tell a landing at home from one away.
    attendances = load_attendances()
    sweep_flights = normalize_flights(records, resolve_airport, tripit_flights)
    require_placeable(sweep_flights)
    try:
        itinerary = itinerary_for(
            merge_flights(sweep_flights.flights),
            schedule,
            home_address=home,
            home_airports=home_airports,
            unplaced=sweep_flights.unplaced,
            attendances=attendances,
        )
    except AmbiguousTransport as exc:
        raise FlightsUnplaceable(
            f"{exc}; the next sweep plans again once byAir resolves its airports"
        ) from exc

    calendar = GoogleCalendarClient()

    # --- V3: boarding-block presence on the byAir calendar ---
    boarding_ends = _boarding_block_end_times(
        calendar, _find_events_args, _items, config.get("byair_calendar_id"), now
    )

    def boarding_present(flight) -> bool:
        # A boarding block ends at ~departure; match it to this flight by time.
        dep = flight.effective_dep
        return any(abs((be - dep).total_seconds()) < 1800 for be in boarding_ends)

    # --- current blocks ---
    # The fetch MUST cover every desired airport leg. Those legs are anchored to
    # flight times across the whole itinerary (months out), with no future bound,
    # so a fixed +21d window left every farther leg unmatched — a fresh block each
    # sweep, never deduped: the far-future duplicate storm. Extend time_max past
    # the last flight so reconcile can see and drain those piles. The +21d floor
    # keeps a sensible minimum when the itinerary is empty or entirely near-term.
    blocks_time_max = now + timedelta(days=21)
    latest_flight = _latest_itinerary_instant(records, tripit_flights)
    if latest_flight is not None:
        blocks_time_max = max(blocks_time_max, latest_flight + timedelta(days=1))
    raw = calendar.find_events(
        _find_events_args(
            calendar_id="primary",
            time_min=(now - timedelta(days=2)).isoformat(),
            time_max=blocks_time_max.isoformat(),
        )
    )
    current_blocks = [b for b in (parse_block(e) for e in _items(raw)) if b is not None]

    # --- meeting side: fetch calendar, mask flights by IDENTITY (R5), scan ---
    # scan() requires a non-empty home_address. If neither the config nor the
    # user_profile provided one (#162), SKIP the meeting side with a diagnostic
    # rather than letting scan raise and take the airport side down with it — the
    # whole cycle must not be DOA over a missing home.
    meeting_blocks: list[DesiredBlock] = []
    # Bound before the home guard: the lodging side reads it either way, and a
    # conditional-expression short-circuit is too subtle to rely on.
    sweep_verdicts: dict | None = None
    meeting_skipped: list[str] = []
    meeting_held: list[HeldLeg] = []
    operator_zone: str | None = None
    postarrival_meetings: list[PostarrivalMeeting] = []
    # Once the venue event ends it still supplies the origin of the upcoming
    # flight's drive. Read back to landing only for a current airport stop.
    airport_stop = itinerary.airport_stop_at(now)
    try:
        events = exclude_drive_block_events(
            CalendarFetcher().fetch_window(
                time_min=airport_stop.landed if airport_stop else now,
                time_max=now + SWEEP_WINDOW,
            )
        )
    except (GoogleCalendarError, urllib.error.URLError):
        if home:
            raise  # preserve the established meeting-side failure behavior
        events = []
        unmasked_events: list = []
        busy_windows = None
    else:
        # The talk-prep gate reads the window before flight masking (#381): a
        # Prep hold is never a flight, and the engine's own drive blocks are
        # already out (one would otherwise abut every talk it serves).
        unmasked_events = list(events)
        events = [
            e
            for e in events
            if not (isinstance(e, dict) and is_flight_event(e.get("summary"), known_codes))
        ]
        busy_windows = _calendar_busy_windows(events)
    vehicles = _EVVehicles(config.get("ev_planning"), now)
    admission = RouteAdmission(
        current_blocks,
        now=now,
        needs_live_route=vehicles.needs_live_route if busy_windows is not None else None,
    )
    venue_near: frozenset[tuple[str, str]] = frozenset()
    if home:
        from conference_attendance import DEFAULT_VENUE_RADIUS_METERS

        radius = config.get("venue_radius_meters", DEFAULT_VENUE_RADIUS_METERS)
        if isinstance(radius, bool) or not isinstance(radius, int) or radius < 0:
            raise ValueError("venue_radius_meters must be a non-negative integer; repair config")
        venue_near = attendance_nearby(
            events, attendances, maps, radius, quota_unknown=flag_missing_classification
        )

    # Commutes do not need a drive verdict. Plan them first so they can rule
    # out check-in span reuse and their current route results are already known.
    attendance_blocks, attendance_skipped, attendance_held = attendance_desired_blocks(
        attendances,
        itinerary=itinerary,
        route=route,
        now=now,
        window=SWEEP_WINDOW,
        busy_windows=busy_windows,
        admission=admission,
    )
    classification = None
    if home:
        skips = load_active_skips(now)

        def anchor_for(at: datetime) -> tuple[str | None, str | None]:
            return meeting_anchor(itinerary, at)

        # A trip the operator DRIVES to is resolved before the meeting side, so
        # that trip's own events are spared the away-suppression: with a
        # check-in stamped after the first event the anchor resolves home, the
        # getting-there drive routes home→venue at its true length, and the cap
        # would delete the event the trip exists for (#242).
        # One read of the verdict store per sweep, shared by both sides: the
        # meeting side decides which trips are drives, the lodging side plans
        # them. Two reads straddling the store's own prune could disagree about
        # an operator answer within one sweep (#243 review).
        sweep_verdicts = load_verdicts(now)
        trips = find_drive_trips(schedule, now=now, window=SWEEP_WINDOW)
        classification = classification_drives(
            trips,
            home=home,
            route=route,
            route_cache=route_cache,
            verdicts=sweep_verdicts,
            admission=admission
            if trips and _no_meeting_drives(events, attendances, venue_near, anchor_for=anchor_for)
            else None,
            contexts=context_from_blocks(trips, attendance_blocks),
        )
        # Classification may reuse a failure already cached by attendance.
        # Mark only missing evidence that could affect trip membership.
        for trip, drive in classification.items():
            recorded = sweep_verdicts.get(trip.key)
            if (
                recorded is not None
                and recorded.is_operator_answer
                and recorded.verdict == VERDICT_FLY
            ):
                continue
            if drive is None:
                flag_missing_classification((home, trip.address))
        driving = driving_trips(
            trips,
            route=classification_route,
            home_address=home,
            verdicts=sweep_verdicts,
            classification=classification,
        )

        def unreachable(meeting: MeetingClass, origin: str) -> bool:
            # Where meeting_desired_blocks plans no drive at all (#391
            # Amendments 5-6): both ways resolve past ROAD_TRIP_MAX off a
            # driven trip. A route Maps cannot resolve is unknown, not far.
            location = meeting.location
            if location is None:
                return False
            pairs = ((origin, location), (location, origin))
            drives = tuple(route(*pair) for pair in pairs)
            if any(drive is not None and drive <= ROAD_TRIP_MAX for drive in drives):
                return False  # the missing direction cannot make the meeting far
            if any(drive is None for drive in drives):
                if all(
                    drive is not None or pair in maps.quota_unknown_pairs
                    for pair, drive in zip(pairs, drives, strict=True)
                ) and not _trip_presence(driving, [meeting], route=route, itinerary=itinerary):
                    for pair, drive in zip(pairs, drives, strict=True):
                        if drive is None:
                            flag_missing_classification(pair)
                return False
            return not _trip_presence(
                driving, [meeting], route=classification_route, itinerary=itinerary
            )

        meetings = scan(
            events,
            now=now,
            home_address=home,
            skip_state=skips,
            anchor_for=anchor_for,
            flight_windows=[],
            flight_summaries=[],
            attendances=attendances,
            venue_near=venue_near,
            return_anchor_for=anchor_for
            if any(row.schema_version == 2 for row in attendances)
            else None,
            unreachable=unreachable,
        )
        # Meeting drives are written and announced in the operator's current
        # zone (#301): the clock they are reading, not the offset a source
        # event dragged home from a trip. One reader spawn per sweep; an
        # unavailable zone keeps each meeting's own (the reader says why on
        # stderr).
        operator = read_operator_tz()
        operator_zone = operator.tz if operator is not None else None
        # Scan keeps declined, cancelled, all-day and virtual invites for
        # audit. None establish physical trip presence. Keep timed events at
        # the anchor, which can still set a trip's first/last flags.
        participating = [
            meeting
            for event, meeting in zip(map(_parse_event, events), meetings, strict=True)
            if not event.cancelled
            and not event.declined
            and not event.all_day
            and not _is_virtual(meeting.location)
        ]
        presence = _trip_presence(
            driving, participating, route=classification_route, itinerary=itinerary
        )
        postarrival_meetings = postarrival_meetings_from(
            meetings, skip_state=skips, now=now, driving_to=frozenset(presence)
        )
        # A talk with a talk-prep Prep hold arrives at the hold's start (#381).
        # Read-only, per-sweep, sequential; nothing is persisted.
        prep_arrival, prep_unavailable = prep_targets(meetings, unmasked_events, PrepWindows())
        meeting_blocks, meeting_skipped, meeting_held = meeting_desired_blocks(
            meetings,
            route=route,
            driving_to=presence,
            display_tz=operator.tz if operator is not None else None,
            booked=booked_trips(schedule),
            prep_arrival=prep_arrival,
            prep_unavailable=prep_unavailable,
            admission=admission,
        )
    else:
        meeting_skipped = [
            "meeting side skipped: no home_address (flight-assist config and "
            "user_profile current_home both empty) — see #162"
        ]

    meeting_blocks.extend(attendance_blocks)
    meeting_skipped.extend(attendance_skipped)
    meeting_held.extend(attendance_held)

    # --- lodging side: the getting-there legs of a flight-less trip (#231) ---
    # Runs after the meeting side because it reads the local drives already
    # planned: the outbound leg must land before the first of them leaves the
    # hotel, not merely by TripIt's nominal check-in stamp.
    pending_verdicts: list[TripPlan] = []
    (
        lodging_blocks,
        lodging_skipped,
        drive_or_fly_questions,
        meeting_blocks,
        lodging_held,
    ) = _plan_lodging_legs(
        schedule=schedule,
        home=home,
        route=route,
        classification_route=classification_route,
        now=now,
        meeting_blocks=meeting_blocks,
        verdicts=sweep_verdicts,
        admission=admission,
        classification=classification,
        pending_verdicts=pending_verdicts,
    )

    # Validate freshness against the location read, not the start of the sweep.
    live_fix = _live_location_fix(datetime.now(UTC), MAX_LIVE_ORIGIN_AGE_MINUTES)
    live_origin = f"{live_fix[1]},{live_fix[2]}" if live_fix is not None else None

    result = build_plan(
        flight_records=records,
        resolve_airport=resolve_airport,
        meeting_blocks=meeting_blocks,
        lodging_blocks=lodging_blocks,
        current_blocks=current_blocks,
        route=route,
        classification_route=classification_route,
        tripit_flights=tripit_flights,
        active_index_unavailable=active_ids is None,
        boarding_present=boarding_present,
        now=now,
        schedule=schedule,
        home_address=home,
        home_airports=home_airports,
        live_origin=live_origin,
        live_fix=live_fix,
        held=meeting_held + lodging_held,
        itinerary=itinerary,
        postarrival_meetings=postarrival_meetings,
        adjust_drives=_ev_adjuster(config, route, route_distances, now, busy_windows, vehicles),
    )

    skipped = list(result.skipped) + list(meeting_skipped) + list(lodging_skipped)

    if membership_unknown:
        # Proximity and trip classification can change which legs exist at all.
        # An unknown here can otherwise create a duplicate or orphan a valid
        # block. Don't run finish_sweep: even an empty plan ages notice records.
        reason = (
            "Google Matrix quota held with unresolved classification; calendar plan not applied"
        )
        print(f"[drive-engine] skip: {reason}", file=sys.stderr)
        skipped.append(reason)
        payload = (
            build_shadow_payload(ReconcilePlan(), skipped)
            if _shadow_mode()
            else build_sweep_payload(ApplyResult(), skipped)
        )
    else:
        _persist_lodging_verdicts(pending_verdicts, now=now)

        # Best-effort, never a gate on applying a valid plan.
        if static_facts_dirty():
            _persist_static_facts_best_effort(static_facts)

        payload = finish_sweep(
            result.plan,
            skipped,
            calendar=calendar,
            drive_or_fly_questions=drive_or_fly_questions,
            held=result.held,
            current_blocks=current_blocks,
            display_zone=operator_zone,
            now=now,
            rate_limited_pairs=maps.rate_limited_pairs,
        )
    if active_ids is None and any(block.kind in _AIRPORT_KINDS for block in current_blocks):
        print(f"[drive-engine] {_INDEX_UNAVAILABLE}", file=sys.stderr)
        payload["data"]["flight_index_warning"] = _INDEX_UNAVAILABLE
    payload["data"]["origin_sources"] = list(result.origin_sources)
    payload["data"]["distance_matrix_attempts"] = raw_maps.distance_matrix_attempts
    diagnostics = getattr(raw_maps, "distance_matrix_diagnostics", None)
    if diagnostics is not None and (daily := diagnostics()) is not None:
        payload["data"]["distance_matrix_daily"] = daily
    return payload


def _missing(
    held: tuple[HeldLeg, ...] | list[HeldLeg], current: list[ParsedBlock]
) -> list[HeldLeg]:
    """The announced held legs with no block on the calendar — drives the
    engine failed to plan, simply absent rather than kept."""
    present = {(block.identity, block.kind) for block in current if block.identity is not None}
    return [leg for leg in held if leg.announce and leg.key not in present]


def _unplanned_notices(
    held: tuple[HeldLeg, ...], current: list[ParsedBlock], *, now: datetime
) -> list[HeldLeg]:
    """The missing legs due a notice this sweep (`unplanned_notices.due_notices`).

    A notice store that cannot be written costs this sweep's notices, never the
    plan: the legs stay held and the next sweep tries again."""
    try:
        return due_notices(_missing(held, current), now=now)
    except OSError as exc:
        print(
            f"[drive-engine] unplanned-notices could not be recorded ({exc}); "
            "no unplanned-drive notice this sweep",
            file=sys.stderr,
        )
        return []


# What the operator can check for a drive the engine cannot plan, by leg family.
_UNPLANNED_CHECK = {
    "airport": "the flight in byAir",
    "meeting": "the event's location and time",
    "lodging": "the stay's address in TripIt",
}


# With the router rate-limited, a leg this far from its drive is not yet news.
_RATE_LIMIT_NOTICE_WINDOW = timedelta(hours=3)


def _unplanned_line(leg: HeldLeg, zone: str | None, rate_limited: bool = False) -> str:
    """One operator line for a drive the engine cannot plan: the drive, when,
    the reason after the leg's diagnostic tag, and what to do about it.
    An overlap notice (#391) is its own complete line."""
    if leg.kind == OVERLAP_NOTICE_KIND:
        return leg.reason
    when = ""
    if leg.when is not None:
        local = leg.when
        if zone:
            try:
                local = leg.when.astimezone(ZoneInfo(zone))
            except (ZoneInfoNotFoundError, ValueError):
                local = leg.when.astimezone(UTC)
        when = f" ({local.strftime('%a %b %d, %H:%M')})"
    reason = leg.reason.split(": ", 1)[1] if ": " in leg.reason else leg.reason
    check = _UNPLANNED_CHECK.get(leg.kind.split("_", 1)[0], "the trip's details")
    if rate_limited:
        return (
            f"Couldn't plan {leg.summary}{when}: the routing service is rate-limited "
            "or out of quota. The next sweep retries; add the drive to the calendar "
            "yourself if it is urgent."
        )
    return (
        f"Couldn't plan {leg.summary}{when}: {reason}. "
        f"Check {check}, or add the drive to the calendar yourself."
    )


def main() -> int:
    """Run the live unified reconcile and APPLY it — or, under
    `DRIVE_ENGINE_SHADOW`, render the plan and write nothing (#183). Fails
    closed on any error.

    outer-boundary-process-contract:
      caller's silent-failure shape — the scheduler reads a non-zero exit OR
        malformed stdout as "don't wake this cycle";
      what this catch emits — a valid {"wake_agent": ...} payload on stdout
        (traceback on stderr) and exit 0;
      why propagation breaks the contract — an uncaught exception would exit
        non-zero / print no payload, silently disabling the sweep.
    """
    try:
        payload = _run_sweep()
    # outer-boundary-process-contract:
    #   caller's silent-failure shape — the scheduler reads a non-zero exit OR
    #     malformed stdout as "don't wake this cycle";
    #   what this catch emits — a valid {"wake_agent": false, ...} payload on
    #     stdout (traceback on stderr) and exit 0, so the sweep is skipped cleanly;
    #   why propagation breaks the contract — an uncaught exception would exit
    #     non-zero and print no payload, silently disabling the sweep.
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        print(f"drive-engine precheck failed, no wake: {exc}", file=sys.stderr)
        print(json.dumps({"wake_agent": False, "data": {"error": str(exc)}}))
        return 0
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
