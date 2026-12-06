---
name: travel-core
description: "Shared Python library for trip itineraries, planned positions, conference attendance windows, travel schedules, lodging, airport buffers, trip identity, home addresses and operator timezones in nanoclaw-travel. Flight-assist, drive-engine and travel-booking readers import these modules at runtime. Load when maintaining their shared travel-domain behavior; background library only, never invoke as a user workflow."
user-invocable: false
disable-model-invocation: true
---

# Travel Core

Background library bundle — not a workflow and not an action router. It has no steps and must never be executed or invoked; do not parallelize or freelance over it. Its only role is to host shared code that other skills import.

It ships the travel-domain Python modules that more than one skill depends on, so there is one source of truth rather than a copy per skill. The consuming skills put this bundle on `sys.path` (runtime mount `tessl__travel-core`, dev-clone sibling fallback) and import from it.

## Hosted modules

- `itinerary.py` — the operator's position at any instant, read off one timeline of transports and lodging stays. Public surface: `Itinerary` (`position_at`, `base_at`), `AttendanceScope`, `AttendancePresence`, `Transport`, `Position`, `AmbiguousTransport`, `schedule_transports`, `parse_time`, `flight_route`. Its rules live in `itinerary.py` and its tests — do not restate them here. Consumed by the drive engine (`engine`, `position`, `reconcile_sweep`) and through `trip_origin`.
- `trip_origin.py` — the itinerary for callers holding a TripIt schedule. Public surface: `resolve_anchor`, `resolve_effective_home`, `home_airports`, `load_travel_schedule`, and the flight-window / flight-summary helpers the meeting sweep uses. Consumed by flight-assist (`precheck`) and the drive engine (`reconcile_sweep`).
- `airport_lead.py` — the airport clearance / post-arrival buffer policy. Public surface: `resolve_departure_clearance_minutes`, `resolve_post_arrival_minutes`, `departure_class`, `arrival_class`. The classification rules and buffer values live in `airport_lead.py` and its tests. Consumed by flight-assist (`airport_drive_inputs`) and the drive engine.
- `trip_key.py` — the canonical per-trip identifier. Public surface: `trip_key(summary, start)`. Joins `travel-db.json`'s trip slugs to the drive engine's per-trip drive-or-fly verdicts; a second implementation would decide whether a cross-skill read hits or silently misses. Consumed by check-travel-bookings (`build-travel-db`) and the drive engine (`lodging_source`).
- `lodging.py` — the `Check-in:` / `Check-out:` discriminator for the two `Lodging` records TripIt writes per stay. Public surface: `lodging_role`, `hotel_name`, `CHECK_IN`, `CHECK_OUT`. Consumed by nightly-travel-sync (`refresh-travel-schedule`), check-travel-bookings, and the drive engine.
- `operator_tz.py` — the door to the core `current-tz` reader (`skills/current-tz/scripts/read-current-tz.py` in `jbaruch/nanoclaw-core`, spawned at its runtime mount). Public surface: `read_operator_tz`, `OperatorTz`, `CORE_READER_PATH`. Returns the reader's `{tz, local_now, local_date}` triple or `None` on every unavailable shape, each with a stderr line; the outcomes it degrades on live in `operator_tz.py` and its tests. Consumed by flight-assist (`precheck`) and the drive engine (`reconcile_sweep`).
- `addresses.py` — the read-only parse of the trusted profile's canonical `## Addresses` block, owned by `nanoclaw-trusted`'s `trusted-memory`. Public surface: `section`, `values_in`, `read_values`, `profile_path`, `home_metro_names`, `is_home_metro`, `normalize_location`. What an absent value means is each consumer's own call, stated in `addresses.py` and its tests. Consumed by the drive engine (`skills/drive-engine/home_address.py`) and check-travel-bookings.

## Consumer contract

Consumers import this bundle from the sibling skill in the same installation layout. Source checkouts use `travel-core`, Tessl uses `tessl__travel-core`, and ACR uses `acr__jbaruch__nanoclaw-travel__travel-core`. A missing sibling is an installation error, not a reason to import a different channel's copy. See `skills/check-travel-bookings/scripts/build-travel-db.py` for the two-level script example.

- These modules are pure library code (no I/O beyond `trip_origin`'s schedule-file read and `operator_tz`'s reader spawn). Their behavior and tests are the source of truth; do not restate their thresholds or ladders in consumer skills — reference the module.
- Tests live in `tests/test_itinerary.py`, `tests/test_trip_origin.py`, `tests/test_airport_lead.py`, `tests/test_trip_key.py`, `tests/test_lodging.py`, `tests/test_addresses.py`, and `tests/test_operator_tz.py`.
