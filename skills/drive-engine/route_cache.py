"""Cross-sweep cache of drive durations, keyed by (origin, destination) (#437).

Each sweep used to ask Google again for every drive pair, including drives
weeks away, and exhausted the daily Distance Matrix quota within the first few
sweeps after the reset. Google is asked with `departure_time=now`, so a far
drive's answer does not improve by re-asking every 30 minutes. The router
reuses an entry younger than `ROUTE_TTL` for the same scheduled start or
arrival. Within `LIVE_ROUTE_HORIZON`, it requires a recent live estimate.

Hint, not authority (per `coding-policy: stateful-artifacts`), like
`airport_facts_cache`: a missing, unreadable or other-versioned file means
"route from the provider this sweep". Only successful routes are stored, so a
quota or provider failure is never pinned.

State file (see `state-schema.md`):
    <state_dir>/route-cache.json
    {"schema_version": 3, "routes": [{"schema_version", "origin", "destination", "seconds",
      "km" (number or null), "fetched_at" (ISO 8601 UTC), "live_windows", "windows"}]}

stdlib-only per `coding-policy: dependency-management` (Stdlib First).
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from skip_state import state_dir

ROUTE_CACHE_SCHEMA_VERSION = 3
ROUTE_TTL = timedelta(hours=24)
# A drive starting within this horizon is routed live: current traffic matters
# there, and nowhere else since Google is asked with `departure_time=now`. It
# matches the Calendar admission horizon (`reconcile._MATERIAL_UPDATE_HORIZON`).
LIVE_ROUTE_HORIZON = timedelta(hours=2)
_CACHE_FILE = "route-cache.json"


@dataclass(frozen=True)
class CachedRoute:
    seconds: int
    km: float | None
    fetched_at: datetime
    live_windows: frozenset[str] = frozenset()
    windows: frozenset[str] = frozenset()


RouteKey = tuple[str, str]


def _path() -> Path:
    return state_dir() / _CACHE_FILE


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _read_windows(value: object) -> frozenset[str]:
    if isinstance(value, list):
        return frozenset(window for window in value if isinstance(window, str))
    return frozenset()


def load_routes() -> dict[RouteKey, CachedRoute]:
    """The persisted routes, or `{}` when there is no usable cache. Anything
    other than a plain missing file is reported on stderr; malformed entries
    are dropped."""
    path = _path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        print(
            f"[drive-engine] route cache {path} unreadable ({exc}); routing live", file=sys.stderr
        )
        return {}
    if (
        not isinstance(payload, dict)
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") not in (1, 2, ROUTE_CACHE_SCHEMA_VERSION)
        or not isinstance(payload.get("routes"), list)
    ):
        print(f"[drive-engine] route cache {path} unsupported; routing live", file=sys.stderr)
        return {}
    routes: dict[RouteKey, CachedRoute] = {}
    for entry in payload["routes"]:
        if not isinstance(entry, dict):
            continue
        if payload["schema_version"] == 3 and entry.get("schema_version") != 3:
            continue
        origin, destination = entry.get("origin"), entry.get("destination")
        seconds = entry.get("seconds")
        km = entry.get("km")
        fetched_at = _parse_time(entry.get("fetched_at"))
        if (
            not isinstance(origin, str)
            or not isinstance(destination, str)
            or not isinstance(seconds, int)
            or isinstance(seconds, bool)
            or seconds < 0
            or fetched_at is None
        ):
            continue
        if not (
            isinstance(km, (int, float))
            and not isinstance(km, bool)
            and math.isfinite(km)
            and km >= 0
        ):
            km = None
        live_windows = (
            _read_windows(entry.get("live_windows"))
            if payload["schema_version"] >= 2
            else frozenset()
        )
        windows = (
            _read_windows(entry.get("windows")) if payload["schema_version"] >= 3 else frozenset()
        )
        routes[(origin, destination)] = CachedRoute(
            seconds,
            None if km is None else float(km),
            fetched_at,
            live_windows,
            windows | live_windows,
        )
    return routes


def store_routes(routes: dict[RouteKey, CachedRoute], *, now: datetime) -> None:
    """Atomically persist routes younger than `ROUTE_TTL` (temp file + rename).
    A write failure propagates so a broken state dir is visible."""
    payload = {
        "schema_version": ROUTE_CACHE_SCHEMA_VERSION,
        "routes": [
            {
                "schema_version": ROUTE_CACHE_SCHEMA_VERSION,
                "origin": origin,
                "destination": destination,
                "seconds": route.seconds,
                "km": route.km,
                "fetched_at": route.fetched_at.isoformat(),
                "live_windows": sorted(route.live_windows),
                "windows": sorted(route.windows),
            }
            for (origin, destination), route in sorted(routes.items())
            if now - route.fetched_at < ROUTE_TTL
        ],
    }
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def route_when(
    route: Any,
    origin: str,
    destination: str,
    *,
    starts: datetime | None = None,
    arrives: datetime | None = None,
) -> timedelta | None:
    """Ask `route` for a drive that starts or arrives at a known time. The
    sweep's router routes a near-term drive live through `.at`; any other
    `RouteFn` gets a plain call."""
    at: Callable[[str, str, datetime | None, datetime | None], timedelta | None] | None = getattr(
        route, "at", None
    )
    if at is not None:
        return at(origin, destination, starts, arrives)
    return route(origin, destination)
