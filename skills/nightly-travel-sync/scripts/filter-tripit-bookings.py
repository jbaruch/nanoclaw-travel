#!/usr/bin/env python3
"""Filter a Gmail message list (stdin JSON) for TripIt booking confirmations.

Pass --fetch QUERY to fetch sanitized rows instead of reading stdin. Fetch
failures pass through without filtering. A successful filter preserves exit 3
for an incomplete fetch.

Input (stdin):
  JSON array of objects, each with at least a `subject` field. Optional
  fields (`id`, `from`, `date`) are preserved in the matches output so the
  alert can show the agent's choice of metadata.

Output (stdout):
  JSON object `{"matches": [...], "count": N}`.

Match rule:
  Subject starts with the unique TripIt forwarded-confirmation prefix.
  This is the ONLY subject pattern TripIt uses when it ingests a new
  booking from a forwarded confirmation email — Booking confirmed #N,
  Reservation confirmed at, Your Flight Receipt, Travel Reservation
  Center Trip ID, etc. Other tripit.com mail (Pro alerts, friend-shared
  trips, geofenced marketing, platform announcements) does NOT carry
  this prefix and is correctly excluded.
"""

import io
import json
import subprocess
import sys
from pathlib import Path

PREFIX = "Baruch, check out your TripIt itinerary for Fwd:"


def filter_bookings(source):
    try:
        data = json.load(source)
    except json.JSONDecodeError as e:
        print(json.dumps({"error": f"invalid JSON on stdin: {e}"}), file=sys.stderr)
        return 1

    if not isinstance(data, list):
        print(json.dumps({"error": "stdin must be a JSON array"}), file=sys.stderr)
        return 1

    matches = [
        m
        for m in data
        if isinstance(m, dict)
        and isinstance(m.get("subject"), str)
        and m["subject"].startswith(PREFIX)
    ]
    print(json.dumps({"matches": matches, "count": len(matches)}, indent=2))
    return 0


def main():
    args = sys.argv[1:]
    if not args:
        return filter_bookings(sys.stdin)
    if len(args) != 2 or args[0] != "--fetch":
        print("usage: filter-tripit-bookings.py [--fetch QUERY]", file=sys.stderr)
        return 2

    fetch = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("fetch-tripit-emails.py")), args[1]],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if fetch.returncode not in (0, 3):
        return fetch.returncode
    return filter_bookings(io.StringIO(fetch.stdout)) or fetch.returncode


if __name__ == "__main__":
    sys.exit(main())
