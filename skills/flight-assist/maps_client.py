"""Traffic-aware travel time with a Google-primary, TomTom-backup chain.

Used by `phase_markers.py` to compute the "leave by" deadline for the
time-to-leave capability: given the user's current origin and the
flight's departure airport, return the duration with current traffic.
The same client is the shared ground-transit time source for the
`drive-engine` sweep (meetings and airports alike).

Routing chain (mission-critical — "I don't like to be late"):
    1. Google Distance Matrix (primary). Free-form origin/destination
       strings, returns duration with and without traffic in one call.
    2. TomTom (backup), used only when Google fails. TomTom routing is
       coordinates-only, so the backup is *geocode each endpoint →
       route between the coordinates*, not a drop-in. The resulting
       `TravelTime.source` is `"tomtom"` so callers can tell which
       provider answered.

There is deliberately NO no-traffic fallback (e.g. OSRM): a duration
without a live-traffic model is false confidence for a leave-by
deadline. When both providers fail, fail honestly with `MapsError`.

stdlib-only: `urllib.request` + `urllib.parse` + `json` per
`jbaruch/coding-policy: dependency-management` (Stdlib First).

Public API:
    # The skill bundle dir is added to sys.path at invocation time; this
    # module is imported by its bare name (matches nanoclaw-core's convention).
    from maps_client import MapsClient, MapsError, TravelTime

    client = MapsClient.from_env()  # wires the TomTom backup if TOMTOM_API_KEY is set
    result = client.travel_time(
        origin="1 Infinite Loop, Cupertino, CA",
        destination="SFO airport",
    )
    print(result.in_traffic_seconds, result.traffic_factor, result.source)

Errors:
    - `MapsError` wraps non-OK provider statuses (Google `NOT_FOUND`,
      `ZERO_RESULTS`, `OVER_QUERY_LIMIT`; TomTom geocode/route failures)
      and, when the whole chain is exhausted, status
      `ALL_PROVIDERS_FAILED` carrying what each provider reported
    - HTTP / network errors from a provider with no configured backup
      propagate as `urllib.error.URLError` / `urllib.error.HTTPError`
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from maps_daily import MapsDaily, pacific_day
from state import state_dir

_GOOGLE_ENDPOINT = "https://maps.googleapis.com/maps/api/distancematrix/json"
# A `"lat,lon"` place, routed without geocoding.
_COORDINATES = re.compile(r"(-?\d{1,3}(?:\.\d+)?),\s*(-?\d{1,3}(?:\.\d+)?)")

_TOMTOM_GEOCODE_ENDPOINT = "https://api.tomtom.com/search/2/geocode"
_TOMTOM_ROUTE_ENDPOINT = "https://api.tomtom.com/routing/1/calculateRoute"

# Only explicit pair-level negatives. Transport, quota, and ambiguous
# provider failures can still recover on another attempt.
_NO_ROUTE_STATUSES = frozenset(
    {"NOT_FOUND", "ZERO_RESULTS", "TOMTOM_GEOCODE_ZERO_RESULTS", "TOMTOM_ZERO_RESULTS"}
)
_DAILY_REFUSALS = frozenset({"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"})
_STREET_AFTER_VENUE = re.compile(r".+?,\s*(\d+[A-Za-z]?(?:[-/]\d+)?\s+\S.*)")
MapsProvider = Literal["google", "tomtom"]

# TomTom answers 429 when a sweep fires its routes back to back (#435): space
# the calls, and on a 429 wait and retry a couple of times before giving up.
_TOMTOM_MIN_INTERVAL_SECONDS = 0.4
_TOMTOM_429_BACKOFF_SECONDS = (1.0, 3.0)


class MapsError(Exception):
    """A provider failure, optionally definitive for the requested pair."""

    def __init__(self, status: str, message: str, *, definitive_no_route: bool | None = None):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message
        self.definitive_no_route = (
            status in _NO_ROUTE_STATUSES if definitive_no_route is None else definitive_no_route
        )


def _report_quota(
    provider: MapsProvider,
    error: MapsError | urllib.error.URLError,
    report: Callable[[MapsProvider], None] | None,
    *,
    on_google_quota: Callable[[], None] | None = None,
) -> None:
    if (isinstance(error, urllib.error.HTTPError) and error.code == 429) or (
        provider == "google"
        and isinstance(error, MapsError)
        and error.status in _DAILY_REFUSALS | {"GOOGLE_DAILY_HOLD"}
    ):
        if report is not None:
            report(provider)
        if provider == "google" and on_google_quota is not None:
            on_google_quota()


@dataclass(frozen=True)
class TravelTime:
    """One origin→destination travel-time result from a routing provider.

    Fields:
        duration_seconds: Free-flow duration (no current-traffic model)
        in_traffic_seconds: Duration with current traffic conditions
            (None when the provider didn't return a traffic estimate).
            Use this for the time-to-leave deadline when present.
        traffic_factor: in_traffic / duration ratio (1.0 when no traffic
            data; >1.0 when current traffic slows travel)
        distance_meters: Distance between origin and destination
        origin_resolved: The address the provider matched the origin to
        destination_resolved: The address the provider matched the dest to
        source: Which provider answered — "google" or "tomtom"
    """

    duration_seconds: int
    in_traffic_seconds: int | None
    traffic_factor: float
    distance_meters: int
    origin_resolved: str
    destination_resolved: str
    source: str


def _get_json(url: str, timeout: float) -> dict:
    """GET and decode JSON, normalizing transport timeouts to URLError."""
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except TimeoutError as exc:
        raise urllib.error.URLError(exc) from exc


def _traffic_factor(duration: int, in_traffic: int | None) -> float:
    if in_traffic is not None and duration > 0:
        return in_traffic / duration
    return 1.0


class TomTomClient:
    """TomTom geocode + routing backup.

    TomTom routing takes coordinates, not free-form strings, so a single
    `travel_time()` geocodes each endpoint as needed, then routes between
    the coordinates with `traffic=true`. An unmatched venue-prefixed address
    can add one geocode per endpoint.
    """

    def __init__(self, api_key: str, *, timeout: float = 10.0, retry_street_address: bool = True):
        if not api_key:
            raise ValueError(
                "TomTomClient: api_key is empty — set TOMTOM_API_KEY in the env "
                "(create a free key at https://developer.tomtom.com/)"
            )
        self._api_key = api_key
        self._timeout = timeout
        self._last_call = 0.0
        self._retry_street_address = retry_street_address

    def _get(self, url: str) -> dict:
        """Paced GET; a 429 is retried with backoff, then re-raised."""
        backoffs = iter(_TOMTOM_429_BACKOFF_SECONDS)
        while True:
            wait = self._last_call + _TOMTOM_MIN_INTERVAL_SECONDS - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            try:
                return _get_json(url, self._timeout)
            except urllib.error.HTTPError as exc:
                backoff = next(backoffs, None)
                if exc.code != 429 or backoff is None:
                    raise
                time.sleep(backoff)

    @classmethod
    def from_env(
        cls,
        *,
        env_var: str = "TOMTOM_API_KEY",
        timeout: float = 10.0,
        retry_street_address: bool = True,
    ) -> TomTomClient:
        """Construct from the TOMTOM_API_KEY env var."""
        api_key = os.environ.get(env_var, "")
        if not api_key:
            raise ValueError(
                f"TomTomClient.from_env: ${env_var} is unset — create a free key at "
                f"https://developer.tomtom.com/ and add it to OneCLI vault"
            )
        return cls(api_key, timeout=timeout, retry_street_address=retry_street_address)

    def travel_time(self, origin: str, destination: str) -> TravelTime:
        """Geocode both endpoints, then route between them with live traffic.

        Raises:
            ValueError: if either argument is empty
            MapsError: on geocode zero-results or a malformed route response
            urllib.error.HTTPError: on transport failure
        """
        if not origin or not destination:
            raise ValueError("travel_time: origin and destination are required")

        return self._route(self._locate(origin), self._locate(destination))

    def _locate(self, place: str) -> tuple[float, float, str]:
        """`(lat, lon, resolved)` for a place: a `"lat,lon"` pair is taken as is
        (the drive engine routes airports by coordinates, #334), anything else
        is geocoded."""
        point = _COORDINATES.fullmatch(place.strip())
        if point is not None:
            lat, lon = float(point.group(1)), float(point.group(2))
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                return lat, lon, place.strip()
        try:
            return self._geocode(place)
        except MapsError as error:
            address = _STREET_AFTER_VENUE.fullmatch(place.strip())
            if (
                not self._retry_street_address
                or error.status != "TOMTOM_GEOCODE_ZERO_RESULTS"
                or address is None
            ):
                raise
            return self._geocode(address[1])

    def _geocode(self, query: str) -> tuple[float, float, str]:
        encoded = urllib.parse.quote(query, safe="")
        params = urllib.parse.urlencode({"key": self._api_key, "limit": 1})
        url = f"{_TOMTOM_GEOCODE_ENDPOINT}/{encoded}.json?{params}"
        payload = self._get(url)

        results = payload.get("results")
        if not results:
            raise MapsError(
                "TOMTOM_GEOCODE_ZERO_RESULTS",
                f"TomTom geocode returned no match for {query!r}",
                definitive_no_route=results == [],
            )
        position = results[0].get("position") or {}
        lat = position.get("lat")
        lon = position.get("lon")
        if lat is None or lon is None:
            raise MapsError(
                "TOMTOM_MALFORMED_RESPONSE",
                f"TomTom geocode result missing lat/lon for {query!r}",
            )
        resolved = (results[0].get("address") or {}).get("freeformAddress") or query
        return float(lat), float(lon), resolved

    def _route(
        self,
        origin: tuple[float, float, str],
        destination: tuple[float, float, str],
    ) -> TravelTime:
        origin_lat, origin_lon, origin_resolved = origin
        dest_lat, dest_lon, dest_resolved = destination
        path = f"{origin_lat},{origin_lon}:{dest_lat},{dest_lon}"
        params = urllib.parse.urlencode(
            {
                "key": self._api_key,
                "traffic": "true",
                "travelMode": "car",
                "computeTravelTimeFor": "all",
            }
        )
        url = f"{_TOMTOM_ROUTE_ENDPOINT}/{path}/json?{params}"
        payload = self._get(url)

        routes = payload.get("routes")
        if not routes:
            raise MapsError(
                "TOMTOM_ZERO_RESULTS",
                f"TomTom found no route from {origin_resolved} → {dest_resolved}",
                definitive_no_route=routes == [],
            )
        summary = routes[0].get("summary") or {}
        travel_time = summary.get("travelTimeInSeconds")
        distance = summary.get("lengthInMeters")
        if travel_time is None or distance is None:
            raise MapsError(
                "TOMTOM_MALFORMED_RESPONSE",
                "TomTom route summary missing travelTimeInSeconds or lengthInMeters",
            )

        # With traffic=true, travelTimeInSeconds already includes the live
        # delay; computeTravelTimeFor=all adds the free-flow baseline so we
        # can report both, matching the Google duration / in_traffic split.
        free_flow = summary.get("noTrafficTravelTimeInSeconds")
        if free_flow is not None:
            duration = int(free_flow)
            in_traffic: int | None = int(travel_time)
        else:
            duration = int(travel_time)
            in_traffic = None

        return TravelTime(
            duration_seconds=duration,
            in_traffic_seconds=in_traffic,
            traffic_factor=_traffic_factor(duration, in_traffic),
            distance_meters=int(distance),
            origin_resolved=origin_resolved,
            destination_resolved=dest_resolved,
            source="tomtom",
        )


class MapsClient:
    """Google Distance Matrix primary with an optional TomTom backup.

    An admitted `travel_time()` call attempts one Google Distance Matrix
    request. TomTom is used as a backup when Google fails or is held.
    Cache aggressively at the caller level — for the time-to-leave
    capability, one or two queries per flight per day is the target.
    """

    def __init__(
        self,
        api_key: str,
        *,
        timeout: float = 10.0,
        tomtom: TomTomClient | None = None,
        caller: str | None = None,
    ):
        if not api_key:
            raise ValueError(
                "MapsClient: api_key is empty — set GOOGLE_MAPS_API_KEY in the env "
                "(generate at https://console.cloud.google.com/apis/credentials and "
                "enable Distance Matrix and Geocoding APIs)"
            )
        self._api_key = api_key
        self._timeout = timeout
        self._tomtom = tomtom
        self.distance_matrix_attempts = 0
        self._caller = caller
        self._daily = MapsDaily(state_dir() / "maps-daily.sqlite3") if caller is not None else None
        self._held_day: str | None = None
        self._state_error_logged = False

    @classmethod
    def from_env(
        cls,
        *,
        env_var: str = "GOOGLE_MAPS_API_KEY",
        tomtom_env_var: str = "TOMTOM_API_KEY",
        caller: str = "other",
        retry_street_address: bool = True,
        timeout: float = 10.0,
    ) -> MapsClient:
        """Construct from GOOGLE_MAPS_API_KEY, wiring the TomTom backup.

        The TomTom backup is wired only when TOMTOM_API_KEY is set; absent
        it, the client runs Google-only and a Google failure propagates.
        """
        api_key = os.environ.get(env_var, "")
        if not api_key:
            raise ValueError(
                f"MapsClient.from_env: ${env_var} is unset — generate a Maps "
                f"API key with Distance Matrix and Geocoding enabled at "
                f"https://console.cloud.google.com/apis/credentials and add "
                f"it to OneCLI vault"
            )
        tomtom = None
        if os.environ.get(tomtom_env_var):
            tomtom = TomTomClient.from_env(
                env_var=tomtom_env_var,
                timeout=timeout,
                retry_street_address=retry_street_address,
            )
        return cls(api_key, timeout=timeout, tomtom=tomtom, caller=caller)

    @property
    def routing_providers(self) -> tuple[MapsProvider, ...]:
        return ("google", "tomtom") if self._tomtom is not None else ("google",)

    def travel_time(
        self,
        origin: str,
        destination: str,
        *,
        only_provider: MapsProvider | None = None,
        on_quota: Callable[[MapsProvider], None] | None = None,
        skip_provider: Literal["google"] | None = None,
        on_google_quota: Callable[[], None] | None = None,
    ) -> TravelTime:
        """Return travel time for one origin→destination pair.

        Tries Google first; on any Google `MapsError` or transport
        failure, falls back to TomTom when a backup is configured. Per
        `coding-policy: error-handling` "Graceful Fallback": when both
        providers fail, raises `MapsError("ALL_PROVIDERS_FAILED", ...)`
        naming what each provider reported.

        A caller managing cooldowns can restrict this attempt to one provider.
        Explicit quota refusals are reported before fallback, even if the
        fallback succeeds. The callback receives only the provider identity.
        Drive callers can use `skip_provider="google"` for a TomTom-only
        attempt and `on_google_quota` for a no-argument, Google-only callback.

        Raises:
            ValueError: if either argument is empty
            MapsError: on Google failure with no backup, or both failing
            urllib.error.HTTPError: on Google transport failure with no backup
        """
        if not origin or not destination:
            raise ValueError("travel_time: origin and destination are required")

        if skip_provider == "google" and only_provider == "google":
            raise ValueError("travel_time: cannot both skip and require Google")
        if skip_provider == "google" or only_provider == "tomtom":
            return self._tomtom_travel_time(origin, destination, on_quota)

        try:
            return self._google_travel_time(origin, destination)
        except (MapsError, urllib.error.URLError) as google_err:
            _report_quota("google", google_err, on_quota, on_google_quota=on_google_quota)
            if self._tomtom is None or only_provider == "google":
                raise
            try:
                return self._tomtom_travel_time(origin, destination, on_quota)
            except (MapsError, urllib.error.URLError) as tomtom_err:
                raise MapsError(
                    "ALL_PROVIDERS_FAILED",
                    f"Google failed ({google_err}); TomTom backup failed ({tomtom_err})",
                    definitive_no_route=all(
                        isinstance(err, MapsError) and err.definitive_no_route
                        for err in (google_err, tomtom_err)
                    ),
                ) from tomtom_err

    def _tomtom_travel_time(
        self, origin: str, destination: str, on_quota: Callable[[MapsProvider], None] | None
    ) -> TravelTime:
        if self._tomtom is None:
            raise MapsError("NO_BACKUP", "TomTom backup is not configured")
        try:
            return self._tomtom.travel_time(origin, destination)
        except (MapsError, urllib.error.URLError) as error:
            _report_quota("tomtom", error, on_quota)
            raise

    def _google_travel_time(self, origin: str, destination: str) -> TravelTime:
        """Query the Google Distance Matrix API for a single pair.

        Uses `departure_time=now` + `traffic_model=best_guess` so the
        response includes a current-traffic estimate.
        """
        day = pacific_day()
        if self._held_day == day:
            raise MapsError("GOOGLE_DAILY_HOLD", "Google Matrix held until midnight Pacific")
        if self._daily is not None and self._caller is not None:
            try:
                elements = (origin.count("|") + 1) * (destination.count("|") + 1)
                if not self._daily.admit(day, self._caller, elements):
                    self._held_day = day
                    raise MapsError(
                        "GOOGLE_DAILY_HOLD", "Google Matrix held until midnight Pacific"
                    )
            except (OSError, sqlite3.Error) as error:
                self._log_daily_error(error)
                raise MapsError(
                    "GOOGLE_DAILY_HOLD", "Google Matrix admission state unavailable"
                ) from error

        url = self._build_url(origin, destination)
        self.distance_matrix_attempts += 1
        try:
            return self._parse(_get_json(url, self._timeout))
        except MapsError as error:
            if self._daily is not None and error.status in _DAILY_REFUSALS:
                self._held_day = day
                try:
                    if self._daily.hold(day):
                        print(
                            f"Google Matrix quota held until midnight Pacific "
                            f"({day}); attempted elements by caller: {self._daily.counts(day)}",
                            file=sys.stderr,
                        )
                except (OSError, sqlite3.Error) as state_error:
                    self._log_daily_error(state_error)
            raise

    def _log_daily_error(self, error: OSError | sqlite3.Error) -> None:
        if not self._state_error_logged:
            print(f"Google Matrix daily state unavailable: {error}", file=sys.stderr)
            self._state_error_logged = True

    def distance_matrix_diagnostics(self) -> dict | None:
        """Return the current Pacific date and attempted elements by caller."""
        if self._daily is None:
            return None
        day = pacific_day()
        try:
            return {"pacific_day": day, "elements_by_caller": self._daily.counts(day)}
        except (OSError, sqlite3.Error) as error:
            self._log_daily_error(error)
            return None

    def _build_url(self, origin: str, destination: str) -> str:
        query = urllib.parse.urlencode(
            {
                "origins": origin,
                "destinations": destination,
                "departure_time": "now",
                "traffic_model": "best_guess",
                "key": self._api_key,
            }
        )
        return f"{_GOOGLE_ENDPOINT}?{query}"

    def _parse(self, payload: dict) -> TravelTime:
        """Decode the Distance Matrix response into a TravelTime."""
        top_status = payload.get("status", "UNKNOWN")
        if top_status != "OK":
            raise MapsError(
                top_status,
                payload.get("error_message", "Distance Matrix request failed"),
            )

        origins = payload.get("origin_addresses") or [""]
        destinations = payload.get("destination_addresses") or [""]
        rows = payload.get("rows") or []
        if not rows or not rows[0].get("elements"):
            raise MapsError(
                "MALFORMED_RESPONSE",
                "Distance Matrix response had no elements",
            )

        element = rows[0]["elements"][0]
        element_status = element.get("status", "UNKNOWN")
        if element_status != "OK":
            raise MapsError(
                element_status,
                f"Element status from {origins[0]} → {destinations[0]}",
            )

        duration = element.get("duration", {}).get("value")
        distance = element.get("distance", {}).get("value")
        if duration is None or distance is None:
            raise MapsError(
                "MALFORMED_RESPONSE",
                "Distance Matrix element missing duration or distance",
            )

        in_traffic = None
        in_traffic_block = element.get("duration_in_traffic")
        if in_traffic_block and "value" in in_traffic_block:
            in_traffic = int(in_traffic_block["value"])

        return TravelTime(
            duration_seconds=int(duration),
            in_traffic_seconds=in_traffic,
            traffic_factor=_traffic_factor(int(duration), in_traffic),
            distance_meters=int(distance),
            origin_resolved=origins[0],
            destination_resolved=destinations[0],
            source="google",
        )
