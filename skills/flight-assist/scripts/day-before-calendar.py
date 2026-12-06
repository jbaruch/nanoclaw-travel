#!/usr/bin/env python3
"""List the operator's calendar events around a flight for the day-before check.

Used by SKILL.md Step 3's `day_before` row. Reads the flight's state, fetches
the primary calendar across the flight's conflict window, drops events the
operator declined or that were cancelled, and renders every time on the
operator's current clock — so the compose summarizes a list, and makes no
filtering or timezone decision of its own (#300). The rules live in
`day_before_calendar.py`; the zone comes from the core `current-tz` reader via
`travel-core/operator_tz.py`.

Usage:
    day-before-calendar.py <flight_id>

Stdout (single-line JSON):
    {"flight_id": N, "tz": "<iana>" | null,
     "window_start": "<ISO>", "window_end": "<ISO>",
     "events": [{"summary", "location", "all_day", "start", "end", "display", "window"}],
     "skipped_declined_or_cancelled": N}
    {"error": "no_state"}   — the flight has no state on disk (exit 1)
    {"error": "gateway"}    — the OneCLI gateway is not authenticating (exit 1)
    {"error": "tier"}       — this agent's tier is gated from Google (exit 1)
    {"error": "calendar"}   — Calendar or the network failed this call (exit 1)
    {"error": "state"}      — the flight's state record is unreadable, or its
                              departure/arrival does not parse, so there is no
                              window to read (exit 1)

`tz` is the zone the times were rendered in: null when the operator's zone is
unavailable or does not resolve, and `start` / `end` then keep each event's
own offset. Exit 2 on usage errors.

`window` marks a flexible drop-in event. Reachable windows are omitted; listed
windows have already closed by effective flight arrival. This reader has no
venue-specific ground-duration input and makes no extra route/provider call.

Every fixable error names on stderr what to fix and the command to rerun.
Nothing retries on its own: `day_before` fires once per flight, so a check
that went out without its calendar part stays that way unless this script is
rerun. `tier` is gated by design and names no rerun.
"""

from __future__ import annotations

import http.client
import json
import sys
from collections.abc import Callable
from pathlib import Path

_BUNDLE_DIR = Path(__file__).resolve().parent.parent
if str(_BUNDLE_DIR) not in sys.path:
    sys.path.insert(0, str(_BUNDLE_DIR))

# Import travel-core from the same source or installation layout.
_SKILL_DIR = Path(__file__).absolute().parents[1]
_SKILL_PREFIX = _SKILL_DIR.name.removesuffix("flight-assist")
if _SKILL_PREFIX not in ("", "tessl__", "acr__jbaruch__nanoclaw-travel__"):
    raise ImportError("Unrecognized Travel skill installation")
_TRAVEL_CORE = _SKILL_DIR.parent / f"{_SKILL_PREFIX}travel-core"
if not _TRAVEL_CORE.is_dir():
    raise ImportError("Install travel-core alongside this skill in the same channel")
if str(_TRAVEL_CORE) not in sys.path:
    sys.path.insert(0, str(_TRAVEL_CORE))

from calendar_reconcile import _find_events_args, _items  # noqa: E402
from day_before_calendar import calendar_conflicts, conflict_window, resolve_zone  # noqa: E402
from google_calendar_client import (  # noqa: E402
    GatewayNotInjecting,
    GoogleCalendarClient,
    GoogleCalendarError,
    TierAccessRestricted,
)
from operator_tz import OperatorTz, read_operator_tz  # noqa: E402
from state import StateError, read_flight_state  # noqa: E402

# How an operator reruns this check by hand once the cause is fixed.
_RERUN = "python3 /home/node/.claude/skills/tessl__flight-assist/scripts/day-before-calendar.py"


def _emit(payload: dict) -> None:
    print(json.dumps(payload, separators=(",", ":")))


def run(
    flight_id: int,
    *,
    client,
    operator_tz_reader: Callable[[], OperatorTz | None] = read_operator_tz,
    read_state: Callable[[int], dict | None] = read_flight_state,
) -> int:
    """Do the work for one flight and print the result; return the exit code.

    `client`, `operator_tz_reader` and `read_state` are injected so tests run
    without the gateway, the core reader, or on-disk state.
    """
    rerun = f"{_RERUN} {flight_id}"
    try:
        state = read_state(flight_id)
    except (StateError, OSError) as exc:
        print(
            f"day-before-calendar: state for flight_id {flight_id} is unreadable ({exc}) — "
            "fix or remove that state file (the daily sync re-seeds a removed one), "
            f"then rerun `{rerun}`",
            file=sys.stderr,
        )
        _emit({"error": "state"})
        return 1
    if state is None:
        print(
            f"day-before-calendar: flight_id {flight_id} has no state on disk — the "
            "flight-assist precheck seeds it on its next poll of this flight; "
            f"then rerun `{rerun}`",
            file=sys.stderr,
        )
        _emit({"error": "no_state"})
        return 1
    try:
        window = conflict_window(state)
    except ValueError as exc:
        # The seed can write an empty or malformed time; the check still goes
        # out, without the calendar part, rather than dying with no JSON.
        print(f"day-before-calendar: {exc}; then rerun `{rerun}`", file=sys.stderr)
        _emit({"error": "state"})
        return 1
    try:
        raw = client.find_events(
            _find_events_args(
                calendar_id="primary",
                time_min=window[0].isoformat(),
                time_max=window[1].isoformat(),
            )
        )
    except GatewayNotInjecting as exc:
        print(
            f"day-before-calendar: unauthenticated — {exc}; reconnect the Google app in "
            f"OneCLI, then rerun `{rerun}`",
            file=sys.stderr,
        )
        _emit({"error": "gateway"})
        return 1
    except TierAccessRestricted as exc:
        # Gated by design, not broken: a rerun here would fail the same way.
        print(
            f"day-before-calendar: unavailable at this tier — {exc}; the calendar part "
            "needs a tier with Google access, so this check goes out without it",
            file=sys.stderr,
        )
        _emit({"error": "tier"})
        return 1
    except (GoogleCalendarError, OSError, http.client.HTTPException) as exc:
        # GoogleCalendarError includes a malformed 2xx body (the client's own
        # contract); OSError covers its URLError and a connection reset
        # mid-read; HTTPException a truncated body. All are calendar failures.
        print(
            f"day-before-calendar: calendar read failed ({exc}) — the day-before check "
            f"goes out without the calendar part; once Calendar answers, rerun `{rerun}`",
            file=sys.stderr,
        )
        _emit({"error": "calendar"})
        return 1
    reader = operator_tz_reader()
    zone = resolve_zone(reader.tz if reader is not None else None)
    events, skipped = calendar_conflicts(_items(raw), window=window, zone=zone)
    _emit(
        {
            "flight_id": flight_id,
            "tz": zone.key if zone is not None else None,
            "window_start": window[0].isoformat(),
            "window_end": window[1].isoformat(),
            "events": events,
            "skipped_declined_or_cancelled": skipped,
        }
    )
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: day-before-calendar.py <flight_id>", file=sys.stderr)
        return 2
    try:
        flight_id = int(argv[1])
    except ValueError:
        print(f"day-before-calendar: flight_id must be an int, got {argv[1]!r}", file=sys.stderr)
        return 2
    return run(flight_id, client=GoogleCalendarClient())


if __name__ == "__main__":
    sys.exit(main(sys.argv))
