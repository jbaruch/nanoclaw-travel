# Flight-Assist State Schema

Documents the on-disk state files the flight-assist plugin reads and writes. Per `coding-policy: stateful-artifacts`.

## Owner Skill

`flight-assist` (this plugin) is the sole owner. Only this skill migrates `schema_version`. Co-shipped Python readers call the snapshot reader API — `read_active_flights_snapshot` / `read_flight_state_snapshot` — which treats ANY `schema_version` other than the current `STATE_SCHEMA_VERSION` as "no usable prior state" and returns without rewriting the file: below, the owner hasn't migrated the file yet; above, the reading plugin is lagging behind the owner mid-rollout and degrades safely instead of wedging. Owner-side reads stay strict — a `schema_version` above the current raises `StateError` from the owner path (the owner must never run behind its own state files). The separately deployed Host airport reader follows the read-only contract below. See Migration Policy for the Python APIs.

## State Directory

- Production: `/workspace/state/flight-assist/`
- Tests override via `FLIGHT_ASSIST_STATE_DIR` environment variable

## Files

### `config.json`

Plugin-wide configuration set during install via the `/setup` flow.

```json
{
  "schema_version": 9,
  "home_address": "1 Infinite Loop, Cupertino, CA 95014",
  "min_transfer_minutes": 45,
  "byair_calendar_name": "Flighty Flights",
  "byair_calendar_id": "c_abc123@group.calendar.google.com",
  "ev_planning": {
    "schema_version": 1,
    "stop_minutes": 30,
    "reserve_percent": 10,
    "cold_allowance_percent": 20,
    "highway_allowance_percent": 10,
    "default_vehicle": null,
    "event_vehicles": {},
    "person_vehicles": {},
    "event_drivers": {},
    "destination_charges": []
  }
}
```

Fields:

- `schema_version` (int, required) — `CONFIG_SCHEMA_VERSION`, currently `9`
- `venue_radius_meters` (integer, optional, non-negative) — driving-distance venue matching radius for drive-engine row-2 attendance, default 500 metres. Approved exact aliases remain usable. Flight alerts do not interpret it.
- `home_address` (string, optional) — origin used for the time-to-leave capability when no other location is known
- `min_transfer_minutes` (int, optional) — overrides `connection_risk.DEFAULT_MIN_TRANSFER_MINUTES` (45) for the connection-risk capability. Set higher for travellers who routinely connect through hubs with longer minimum connect times (LHR, FRA, JFK with terminal change)
- `byair_calendar_name` (string, optional) — display name of the operator's flight calendar (the byAir calendar in plugin terms; the operator's is literally titled "Flighty Flights"). Operator-supplied data, not hardcoded in plugin code per `rules/flight-data-locality.md`. The calendar `reconcile` script matches this name against the live calendar list once to resolve the calendar ID. Absent → calendar reconciliation no-ops (no flight calendar to write to)
- `byair_calendar_id` (string, optional) — the resolved Google Calendar ID for the flight calendar, cached by `reconcile` after its first name match so later cycles skip the lookup. When present it is used directly and `byair_calendar_name` is not consulted. The Reclaim travel blocks live on the **primary** calendar (content-classified — there is no dedicated Reclaim calendar), so no config field tracks it
- `airport_clearance_domestic_minutes` (int, optional, non-negative) — minutes before departure to be AT the airport for a domestic (incl. intra-Schengen) flight; overrides `airport_lead.BASE_CLEARANCE_DOMESTIC_MINUTES` (60). Airport drive blocks (#90)
- `airport_clearance_international_minutes` (int, optional, non-negative) — same, international flight; overrides `airport_lead.BASE_CLEARANCE_INTERNATIONAL_MINUTES` (120)
- `airport_post_arrival_domestic_minutes` (int, optional, non-negative) — minutes after landing before the drive home can start, domestic arrival; overrides `airport_lead.POST_ARRIVAL_DOMESTIC_MINUTES` (20)
- `airport_post_arrival_intl_us_minutes` (int, optional, non-negative) — same, international arrival INTO the US; overrides `airport_lead.POST_ARRIVAL_INTL_TO_US_MINUTES` (40)
- `airport_post_arrival_intl_abroad_minutes` (int, optional, non-negative) — same, international arrival abroad; overrides `airport_lead.POST_ARRIVAL_INTL_ABROAD_MINUTES` (60). The byAir `delay.index` nudge (low/med/high → +0/+15/+30) stays an `airport_lead` constant, not a config field

- `ev_planning` (object, optional) — non-authorizing planning preferences owned by this skill's `ev_preferences.py`. Absence supplies no selector or charging evidence. The complete nested schema follows.

#### Optional `ev_planning` schema 1

Accepted records contain exactly these fields; no extra fields are admitted:

| Field | Type and bounds |
| --- | --- |
| `schema_version` | Plain integer `1` |
| `stop_minutes` | Plain integer 1–240 |
| `reserve_percent` | Plain integer 0–50 |
| `cold_allowance_percent`, `highway_allowance_percent` | Finite numbers 0–200, excluding booleans |
| `default_vehicle` | Null or exact native alias/VIN, at most 100 characters |
| `event_vehicles` | At most 1,000 native event/drive IDs (512 characters) mapped to literal vehicle selectors (100 characters) |
| `person_vehicles` | At most 100 grounded driver labels (254 characters) mapped to literal selectors (100 characters) |
| `event_drivers` | At most 1,000 event/drive IDs (512 characters) mapped to confirmed driver labels (254 characters) |
| `destination_charges` | At most 100 evidence records in the shape below |

All identifiers are nonempty, trimmed strings without control, format, surrogate, line-separator or paragraph-separator characters. Event IDs and driver labels are literal inputs; attendees never infer a driver. Selectors request a vehicle from the protected native provider and grant no role, enrollment or access.

Each destination-charge record has exactly `schema_version:1`, `vehicle` (100 characters), `destination` (2,000 characters), `available_at` (zoned ISO instant, 50 characters), `energy_kwh` (finite number 0.001–1,000, excluding booleans), and `source` (1,000-character owner-message or native-observation reference). Duplicate vehicle/normalized-destination/instant records refuse. Evidence must bind the selected vehicle, actual destination, time and energy; lodging or a charger name supplies no energy by itself.

Owner reader/writer contract:

- `state.py:read_config` preserves optional EV values opaquely, including unsupported nested schemas or malformed/non-finite values already accepted by the existing JSON reader. Flight alerts and unrelated config consumers do not interpret them.
- `ev_preferences.py:validate_ev_preferences`, the drive sweep and `drive-engine/configure_ev.py` validate the complete nested record before use or intake. Unknown/malformed records hold EV use and replacement with a fixed diagnostic; they never reset or downgrade stored preferences.
- `state.py:write_config` accepts a valid new EV record. An unrelated config update may carry an existing invalid record only when its serialized typed value is unchanged, with an actionable diagnostic. New or modified invalid EV input refuses without replacement.
- All owner entry points, including migration, set-home and calendar reconciliation, atomically replace state through an exclusive same-directory temporary file with mode `0600` established before writing private bytes. Replacement failure preserves the previous file and cleans only that temporary file.
- Config 7→8 migration preserves all prior fields and makes no mapping/measurement claim. Main root-version rules and all existing flight gates remain; shared optional input does not interrupt flight polling.

Config 8→9 is an additive owner migration preserving every prior field. Only `config.json` uses `CONFIG_SCHEMA_VERSION`; active-flight and per-flight records use `STATE_SCHEMA_VERSION`. The Drive sweep uses `read_config_snapshot()`, which reads config versions 8 and 9 without modifying the file. Either version uses the same default when the optional venue radius is absent. The snapshot reader returns an empty config only when the file is absent and `None` for an unsupported version. An unreadable or unsupported config holds the sweep. Have the Flight Assist owner check permissions or restore a known-good compatible config, or upgrade the co-shipped Travel plugin if a newer version wrote it. TripIt sync does not repair config. Install the updated co-shipped readers and retire old active agents before the first config-9 write; an old owner refuses version 9 rather than downgrading it. No new file or config writer is introduced.

### `active-flights.json`

Index of currently-tracked flight IDs. Refreshed daily by the sync-tripit script.

```json
{
  "schema_version": 9,
  "flight_ids": [12345, 67890, 11111]
}
```

Fields:

- `schema_version` (int, required) — currently `9`
- `flight_ids` (list of int, required) — every flight the precheck should poll

Drive uses `read_active_flights_index_snapshot()` to distinguish an accepted empty
index (`[]`) from an absent or unsupported index (`None`). Only the accepted index
authorizes orphan cleanup of airport drives. TripIt planning continues when the
index is absent or unsupported. An indexed flight with no accepted snapshot
stops the sweep before calendar changes. The existing `read_active_flights_snapshot()`
continues to return `[]` for absent and unsupported indexes.

### `sync-health.json` — sync failure counters (#326)

Two independent runs of consecutive failed sync passes, written only by `skills/flight-assist/sync_tripit.py`. It versions independently of the per-flight files.

```json
{
  "schema_version": 1,
  "consecutive_failures": 0,
  "alerted": false,
  "last_error": null,
  "internal_failures": 0,
  "internal_alerted": false,
  "last_internal_error": null
}
```

Fields:

- `schema_version` (int, required) — `SYNC_HEALTH_SCHEMA_VERSION`, currently `1`
- `consecutive_failures` (int ≥ 0, required) — passes that reached byAir and failed since the last clean one
- `alerted` (bool, required) — a `byair_unreachable` event went out for the current byAir run
- The writer persists a pass's transition only after the payload carrying its events is on stdout; a pass that never emitted leaves the record as it was, and a failed write repeats the events next pass (at-least-once)
- `last_error` (str or null, required) — the latest byAir error type
- `internal_failures` (int ≥ 0, required) — passes that died on a local fault before producing a result
- `internal_alerted` (bool, required) — a `sync_internal_error` event went out for the current internal run
- `last_internal_error` (str or null, required) — the exception class of the latest local fault

Gate store: this artifact takes the gate-store exception of `coding-policy: stateful-artifacts` Migration Policy. `alerted` and `internal_alerted` gate a repeat alert for the current failure run, so reading an unaccepted record as "no usable prior state" would clear that gate and re-send the alert. The reader therefore refuses with an actionable `StateError` on any version it does not accept, and the owner migrates and rewrites every older version it accepts, on read (none exist for v1).

Reader contract: `read_sync_health()` returns the zero record for a missing file. An unreadable or misshapen file, or a `schema_version` other than the plain integer `1`, raises `StateError`. `skills/flight-assist/sync_tripit.py` reports that as `health_error` in its payload and on stderr, and still emits the sync's diff. Version 1 has no predecessor to migrate; a bump adds its migration to `read_sync_health()`.

### `current-location.json`

The installed `jbaruch/nanoclaw-host` authority `rules/flight-assist-location.md` owns the producer schema and non-owner reader contract. This consumer never migrates or writes the host snapshot.

Latest known user location. **Owner is the host orchestrator**, not flight-assist — the host writes this file as Telegram live-location updates and message metadata arrive. flight-assist is a non-owner reader per `coding-policy: stateful-artifacts`: it consults the snapshot to resolve the time-to-leave origin (ladder lives in `precheck._resolve_time_to_leave_origin`), validates the documented shape, and returns `None` on any mismatch instead of raising or migrating.

```json
{
  "schema_version": 1,
  "latitude": 59.6519,
  "longitude": 17.9186,
  "captured_at": "2026-05-20T11:42:11Z"
}
```

Fields:

- `schema_version` (int, required) — currently `1`. Tracked separately from `STATE_SCHEMA_VERSION`. The host owns version bumps. `read_current_location` requires equality with `state.CURRENT_LOCATION_SCHEMA_VERSION` and returns `None` on any mismatch
- `latitude` (float, required) — degrees in `[-90, 90]`
- `longitude` (float, required) — degrees in `[-180, 180]`
- `captured_at` (RFC 3339 UTC, required) — when the orchestrator observed the location; consumers apply their own freshness window

Origin-resolution ladder used by `precheck._resolve_time_to_leave_origin`:

1. Fresh snapshot — `now - captured_at <= 30 min` → formatted `"<latitude>,<longitude>"` for the Distance Matrix API
2. `home_address` from `config.json`
3. `None` — caller skips the maps query

The same 30-minute window feeds the at-airport presence check for `time_to_leave` (#349): `state.fresh_live_coordinates` returns the fix only when it is fresh, and `phase_markers.at_departure_airport` compares it to freshly verified byAir departure-airport coordinates. Those coordinates come from `byair.get_airport(depAirport.id)` (same `lat`/`lon` keys as the live-sampled BNA payload), looked up only when a `time_to_leave` could still fire — a fresh fix, Maps configured, the marker unfired, departure inside the 6-hour travel-query window — and refreshed on every qualifying live poll using that response’s current departure-airport ID. Persisted coordinates are diagnostic hints and never suppress a notice without this fresh lookup. Nested `get_flight.depAirport` is not assumed to carry coordinates. A stale, future, missing, or coordinate-less reading is not proof the owner is at the airport, and is not proof they are away.

A `schema_version` mismatch (host bumped) returns `None` from the reader and the precheck falls back to `home_address`, matching the no-snapshot-on-disk path.

### `travel-db.json` — trip-window gate (#147)

`/workspace/group/travel-db.json` is the single source of truth for **which trips are active**. **Owner: `check-travel-bookings`** (`scripts/build-travel-db.py`, run nightly); its schema lives in `skills/check-travel-bookings/state-schema.md` (`trips` map keyed by slug, each with `start`/`end` `YYYY-MM-DD` dates). flight-assist is a **non-owner reader** — it never writes this file and keeps no second trip store.

The primary control is **host-side**: a pre-spawn gate (jbaruch/nanoclaw#754, `src/spawn-gates.ts`) reads this file and does **not** spawn the flight-assist container outside a trip window, so the `*/2` cadence costs nothing off-trip. The precheck's `trip_window.evaluate_trip_window` is **defense-in-depth**: if a container spawns anyway, it reads the same file with the same window and exits before any byAir call — emitting `{"wake_agent": false, "data": {"reason": "outside_trip_window"}}`.

- **Window (mirrors the host byte-for-byte):** a trip covers `now` when `(start − 24h) ≤ now < (end + 24h)`; union over all trips. `FLIGHT_ASSIST_TRAVEL_DB` overrides the path for tests.
- **Fail semantics (asymmetric, safety-relevant):** file **absent** → out of window (no itinerary → nothing to act on); present but **unreadable / not JSON / no well-formed `trips` map** → in window (**fail OPEN**) so a corrupt file never blinds an active trip; **valid** → evaluate, skipping any trip whose dates don't parse. See `trip_window.py` for the implementation.
- **Stacks with the per-flight poll horizon:** the trip-window gate is **trip-level** (should this container run at all); `precheck._POLL_HORIZON_HOURS = 24` is **flight-level** (which flights inside an active trip are close enough to poll). They compose — a long trip stays in-window while individual flights still wait for their 24h poll horizon.

### `flight-<flight_id>.json`

Per-flight state record. One file per tracked flight.

```json
{
  "schema_version": 9,
  "flight_id": 12345,
  "code": "AA2414",
  "ownership": "mine",
  "trip_id": 678,
  "scheduled_dep_time": "2026-05-17T09:00:00-07:00",
  "scheduled_arr_time": "2026-05-17T11:09:00-07:00",
  "dep_airport_id": 20,
  "arr_airport_id": 28,
  "last_polled_at": "2026-05-17T18:42:11Z",
  "last_snapshot": {
    "code": "AA2414",
    "dep_airport_code": "PHX",
    "dep_airport_name": "Phoenix Sky Harbor International Airport",
    "arr_airport_code": "SFO",
    "arr_airport_name": "San Francisco International Airport",
    "computed_status": "boarding",
    "computed_status_detail": "Boarding starts in 36min",
    "computed_phase_progress": 0,
    "computed_phase_risk": "low",
    "computed_phase_overdue": null,
    "dep_gate": "B25",
    "arr_gate": "A26",
    "dep_terminal": "1",
    "arr_terminal": "2",
    "dep_time": "2026-05-17T13:00:00-07:00",
    "arr_time": "2026-05-17T15:02:00-07:00",
    "baggage": null,
    "inbound": {
      "aircraft_model": "Airbus A320",
      "registration": "N660AW",
      "flew": false,
      "predicted_delay_minutes": null
    },
    "position_lat": 37.617678,
    "position_lon": -122.380227
  },
  "phase_markers": {
    "day_before_fired": false,
    "time_to_leave_fired": false,
    "boarding_fired": false,
    "arrival_logistics_fired": false,
    "landed_acknowledged": false,
    "connection_at_risk_fired": false,
    "gate_assignment_fired": false
  },
  "last_wake_at": null,
  "last_wake_reason": null,
  "calendar_events": {
    "boarding": {
      "event_id": "abc123def456",
      "calendar_id": "<byair-calendar-id resolved at runtime>",
      "managed": "created",
      "synced_signature": "2026-05-17T12:24:00-07:00/2026-05-17T13:00:00-07:00"
    },
    "flight": {
      "event_id": "ghi789jkl012",
      "calendar_id": "<byair-calendar-id resolved at runtime>",
      "managed": "adopted",
      "synced_signature": "2026-05-17T13:00:00-07:00/2026-05-17T15:02:00-07:00"
    }
  }
}
```

Top-level fields:

- `schema_version` (int, required) — `9`
- `flight_id` (int, required) — byAir's flight identifier
- `code` (string, required) — the **marketing** flight designator like `"AA2414"` / `"DL4908"` — what the operator booked and recognizes. Seeded by `sync_tripit` from byAir `list_trips` (whose top-level `code` is the marketing designator) and preserved across polls: the precheck poll uses byAir `get_flight`, whose top-level `code` is the **operating** designator for a codeshare (e.g. `9E4908`, Endeavor operating DL4908), so the poll never overwrites this field. `sync_tripit` also refreshes it from `list_trips` on every retained flight each daily run, healing records a pre-fix poll may have poisoned with the operating designator (#159 Bug 1)
- `ownership` (string, required) — `"mine"` or `"friend"`
- `trip_id` (int, required) — byAir's trip identifier (groups multi-leg trips)
- `scheduled_dep_time`, `scheduled_arr_time` (RFC 3339 with offset, required)
- `dep_airport_id`, `arr_airport_id` (int, required) — byAir airport IDs
- `last_polled_at` (RFC 3339 UTC, required) — wall-clock time of the last byAir fetch; cadence-gating consults this
- `last_snapshot` (object, optional) — the slim ~1KB operational slice from byAir; `null` on the first run before the precheck has fetched anything
- `traffic_recheck` (object, optional) — precheck-owned admission metadata for early Maps checks. Contains only `signature` (digest of the current origin, destination, airport identity and flight timing inputs) and `not_before` (RFC 3339 timestamp). A successful early estimate may defer another unchanged query for up to 30 minutes, ending at least 30 minutes before its projected leave-by. Missing or unusable metadata, changed inputs, or a failed query do not defer the next eligible poll. No Maps response or duration is stored here, and leave-by decisions still use a fresh estimate.

Precheck uses byAir’s live departure for leave-by decisions when it parses, otherwise the booked departure. It stops Maps queries at that effective departure. A pending leave-by notice for the same effective departure can be retried from the delivery store without another traffic estimate, subject to the flight and airport-presence checks.
- `phase_markers` (object, required) — once-per-flight consumed gates; new notification flags advance only from acknowledged successful sends, while true legacy flags remain consumed
- `last_wake_at` (RFC 3339 UTC, optional) — when the agent was last woken for this flight
- `last_wake_reason` (string, optional) — the most recent wake reason for debug
- `calendar_events` (object, optional) — the ledger of flight-assist-owned/adopted Google Calendar events for this flight, keyed by event kind. Absent or `{}` means none are tracked yet. Validated structurally (object) by `state.py`; the per-entry shape below is owned and deep-validated by the calendar-reconcile planner (`calendar_plan.py`) — the same split as `last_snapshot` ↔ `byair_client`. The map is the source of truth for O(1) update/delete and doubles as the teardown tombstone when a flight leaves `active-flights.json` (the reconciler still holds the event IDs after the flight is gone). Tombstone lifecycle: when a flight drops from the upstream index, `sync_tripit` retains `flight-<id>.json` instead of deleting it if this map is non-empty; the reconcile sweep then deletes the managed events off the ledger and archives (removes) the state file once teardown settles — every teardown delete succeeded, or the flight has completed and its events are left as a record. A failed delete keeps its entry, so the tombstone is retained for the next cycle's retry

`calendar_events` entries — one per kind, kind ∈ `{boarding, flight}`:

- `boarding` — the flight-assist-created boarding block (boarding-start → departure). `managed` is always `"created"`; flight-assist owns its full lifecycle (create / shift / delete)
- `flight` — the byAir-created flight event flight-assist adopted by tagging. `managed` is always `"adopted"`; flight-assist shifts it (delta-only) and deletes it on a true switch/cancel byAir left stale, but never casually

Each entry's fields:

- `event_id` (string, required) — the Google Calendar event identifier
- `calendar_id` (string, required) — the calendar the event lives in (the byAir calendar for both the boarding block and adopted flight events; byAir writes the flight events there and flight-assist places the boarding block alongside them). The byAir calendar's ID is resolved at runtime from the operator's flights calendar — never hardcoded in the plugin
- `managed` (string, required) — `"created"` (flight-assist authored it) or `"adopted"` (flight-assist tagged a byAir-authored event). Drives delete semantics: `created` is freely deletable, `adopted` is deleted only on a true switch/cancel
- `synced_signature` (string, required) — the `<start>/<end>` instant pair flight-assist last wrote, so the planner can no-op when the live event already matches byAir truth instead of re-writing every cycle

`last_snapshot` fields (mirrors the post-filter byAir slice — see `byair_client.py`'s `get_flight()` output; this dict is what `wake_rules.py` will diff against in PR #6):

- `code` — the marketing flight designator, kept aligned with the top-level `code` (the poll aligns the snapshot to the canonical display code so no reader surfaces the operating designator — #159 Bug 1)
- `dep_airport_code`, `arr_airport_code` (string, optional) — the departure/arrival airport IATA/display code (e.g. `"JFK"`, `"BNA"`), captured off the byAir flight payload's `depAirport`/`arrAirport`. The compose step renders the airport from these resolved values rather than free-typing a name off the numeric `dep_airport_id`/`arr_airport_id` alone (#159 Bug 2)
- `dep_airport_name`, `arr_airport_name` (string, optional) — the departure/arrival airport display name (e.g. `"Nashville International Airport"`), captured off the same payload. Paired with the codes so the compose has a human name without a second lookup
- `computed_status` — enum: `"scheduled"`, `"check_in_open"`, `"boarding"`, `"departed"`, `"en_route"`, `"landed"`, `"cancelled"`, `"diverted"`
- `computed_status_detail` — human-readable phase prose ("Departing in 3h 20min")
- `computed_phase_progress` (float 0..1, optional) — elapsed fraction of the current phase
- `computed_phase_risk` (string, optional) — `"low"`/`"warning"`/`"danger"`; only for `check_in_open` and `boarding`
- `computed_phase_overdue` (bool, optional) — `true` when departed/en_route is overdue
- `dep_gate`, `arr_gate` (string, optional) — gate numbers as they appear on the board
- `dep_terminal`, `arr_terminal` (string, optional)
- `dep_time`, `arr_time` (RFC 3339 with offset, optional) — actual times, may be ahead of or behind scheduled
- `baggage` (string, optional) — baggage carousel claim once revealed
- `inbound` (object, optional) — Find My Plane data: `aircraft_model`, `registration`, `flew`, `predicted_delay_minutes`
- `position_lat`, `position_lon` (float, optional) — last known aircraft position
- `aircraft_model` (string, optional) — byAir's top-level aircraft model. Consumed by the calendar `reconcile` boarding-lead resolver (`boarding_lead.py`), which falls back to `inbound.aircraft_model` when this is absent or empty
- `dep_lat`, `dep_lon`, `arr_lat`, `arr_lon` (float, optional) — departure/arrival **airport** coordinates (distinct from `position_lat`/`position_lon`, which track the aircraft). The boarding-lead resolver uses them for the transoceanic (TATL/TPAC) check; when any is absent it skips that check and falls back to aircraft size. `dep_lat`/`dep_lon` are populated from `byair.get_airport(depAirport.id)` when a fresh GPS fix needs them for a `time_to_leave` that could still fire (#349), and refreshed from the live airport identity on every qualifying poll; persisted coordinates are not used as presence authority. `arr_lat`/`arr_lon` remain unpopulated until their byAir field names are confirmed (#55 runtime facts)

`phase_markers` booleans — `true` consumes the corresponding gate for this flight. New notification flags are copied from confirmed delivery receipts; a wake alone leaves them false. Existing true flags are consumed legacy attempts and do not prove delivery. `landed_acknowledged` remains the separate user-acknowledgement flag:

- `day_before_fired` — T-24h sanity check
- `time_to_leave_fired` — Traffic-aware leave-by alert
- `boarding_fired` — Status transition to `boarding`
- `arrival_logistics_fired` — T-arr−15min logistics push
- `landed_acknowledged` — User acknowledged the landing notification
- `connection_at_risk_fired` — Cross-flight: projected transfer window on this leg-2 has fallen below `min_transfer_minutes`. Carried on the leg-2 (downstream) record so the marker survives leg-1 landing
- `gate_assignment_fired` — The once-per-flight gate + terminal readout is consumed after acknowledged delivery. Before that receipt, departure gate moves coalesce into the pending readout; on a readout wake the redundant departure gate_change is dropped while an arrival-gate move can still surface. A flight already boarding or gone, whose readout is unreachable, surfaces gate moves directly

## Read-only airport parking input

Contract: flight-assist-airport-parking-read-v1
Reader compatibility: flight-assist-airport-parking-read-v2

The private NanoClaw Host airport parking producer may read these files in the
current verified owner's flight-assist state, only after the matching Host
authority and protected airport enrollment allow it. Flight Assist remains the
sole writer.

- Accept only integer schemas 9 and 10 for `active-flights.json` and each
  indexed `flight-<flight_id>.json`, independently. The index and records may
  have different supported versions, including within the same trip. Require
  unique positive integer index IDs and matching embedded flight IDs. Only
  indexed records with `ownership: "mine"` count as owner flights.
- Both versions use the same in-memory parking projection. Use trip and airport
  IDs, scheduled departure and arrival, poll time, and the needed
  `last_snapshot` fields (airport codes, departure airport name, operational
  departure and arrival times, and computed status). Use scheduled times when
  operational times are absent. Ignore `traffic_recheck` in both versions,
  including v10 provider quota and recovery metadata, as well as calendar
  state and notice markers.
- Read only the home-address field of co-shipped `config.json` schema 9. It is
  private routing input, not notice content or approval.
- Read bounded consistent regular files from the verified state directory. A
  missing, malformed, unreadable, inconsistent, or unsupported input is
  incomplete, not an empty trip. Hold parking processing on incomplete input.
  Do not migrate, repair, or write any of these files.

This read supplies trip timing and identity evidence only. It does not enroll a
vehicle, grant a provider call, authorize any notice, or enable the producer.

Version 0.3.40 declares v2 reader compatibility without changing the writer.
Flight Assist still writes schema 9, and the single v1 contract marker keeps
the incumbent Host reader supported for that state. The separate v2 declaration
does not make the incumbent reader compatible with schema 10. Install this
contract and deploy and verify the Host dual reader against the v2 declaration
before enabling any schema-10 writer, including owner reads that migrate files
on disk. Files migrate independently, so keep dual acceptance until no schema-9
index or flight records remain. Config stays at schema 9 throughout.

## `maps-daily.sqlite3` — Google Distance Matrix quota days

`maps_daily.py` owns this store in the flight-assist state directory. Database and row schema versions are 1. `elements` records attempted elements keyed by Pacific calendar date and caller. `holds` records Pacific days when Google returned a daily refusal. Admission checks and element increments occur in one transaction. A hold applies through the end of its Pacific date, including across sweeps and client restarts.

Drive Engine and Flight Assist use the shared store through `MapsClient.from_env`. Diagnostics expose the current date and counts as `distance_matrix_daily` in sweep output. Counts include refused and failed dispatch attempts. On a daily refusal the first writer logs the counts. As a quota gate, the store withholds Google admission if unreadable or on an unsupported version. The logged error identifies the state failure and TomTom remains available.

## `maps-quota.json` — provider cooldowns

Flight Assist precheck alone reads and writes this optional file while holding
its existing `notifications.lock`. It uses a private (owner read/write) temporary
file and atomic replacement. On load, the opened file must be regular, owned by
precheck's effective UID, and have mode `0600`. A quota observation commits
independently of a per-flight snapshot write. No other reader or writer uses
this file, and it does not change the flight, index, config, or
`traffic_recheck` formats.

```json
{
  "schema_version": 2,
  "flights": {
    "12345": {
      "schema_version": 2,
      "signature": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "deadlines": {"google": "2026-05-18T16:00:00+00:00"}
    }
  }
}
```

The file is limited to 768 KiB and 2,048 flight rows. Keys inside `flights` are
canonical positive decimal flight IDs of at most 20 digits. The file and each
flight row require `schema_version` with the plain integer `2` on new writes. Each row also
requires the lowercase SHA-256 quota scope signature and one or both provider
deadlines (`google`, `tomtom`) as UTC RFC 3339 timestamps. It may include
`hint`, an object with exactly `kind` (`quota_refusal` or `failed_probe`) and
`provider` (a provider with a deadline in that row). Unknown fields and
duplicate keys are rejected. The file contains no routing strings, estimates,
provider responses, or notice state.

Only explicit provider quota replies create or extend deadlines. A new deadline
is capped at 30 minutes from the refusal and at the latest leave-by at that time.
Precheck caps Google deadlines at the next Pacific midnight when writing them
and checks the cap again when reading or pruning. The leave-by cap is set when
the refusal is recorded.
The scope follows the flight and departure airport, independent of the origin,
GPS availability, or departure time. Traffic rechecks still use the exact route
inputs. Precheck prunes expired deadlines and inactive flight IDs. It prefers an
available provider. If that provider fails for a non-quota reason, it may probe
the held alternate once. A failed probe suppresses further single-held-provider
probes until its hold expires. When all configured providers are cooling,
it probes at most one on an otherwise eligible poll, favoring the alternate
after a failed probe, then the earliest expiry, then the alternate after the
last quota refusal. A timeout never extends a hold. A successful probe clears
its provider's hold. Leave-by decisions still require a fresh estimate.

This file takes the gate-store exception of `coding-policy: stateful-artifacts`
because a live row can prevent a provider dispatch. Absence means no prior
quota state. Present malformed, unreadable, or unsupported state is not treated
as empty. Precheck reports how to restore the file and withholds Maps decisions
without stopping flight polling or unrelated and pending notices. A failed
save leaves the previous record in place and withholds new Maps decisions for
the rest of the cycle. Precheck accepts
schema 1 and upgrades retained rows during pruning. Schema 1 did not guarantee
that Google deadlines stayed within the refusal day. For these rows, precheck
uses the next Pacific midnight after the earliest possible refusal (the deadline
minus 30 minutes). This can expire a legacy hold issued just after midnight
early. A schema-1-only reader refuses schema 2 with a repair diagnostic.

## Atomic Writes

Every `write_*` helper uses write-to-tmp + `os.replace` in the same directory so a kill mid-write doesn't leave a half-written file. Cross-device renames are not atomic — the state dir must live on a single filesystem.

## Migration Policy

Today `STATE_SCHEMA_VERSION` and `CONFIG_SCHEMA_VERSION` are both `9` and evolve independently.

`state.py`'s owner-side read helpers (`read_config`, `read_active_flights`, `read_flight_state`) enforce these rules against their selected version on `schema_version`:

- Equal to current → return the payload
- Higher than current → `StateError` (the owner is authoritative for its schema and must never run behind its own state files; never silently downgrade)
- Lower than current → run the owner-side migration in `_migrate`, rewrite at the current version, return the upgraded payload
- Missing, wrong type (non-int, including `bool`) → `StateError` with actionable repair message

Co-shipped Python readers (such as sync-tripit) call the dedicated snapshot entry points: `read_active_flights_snapshot()` and `read_flight_state_snapshot(flight_id)`. These mirror the owner-side functions' return shapes but treat ANY `schema_version` other than `STATE_SCHEMA_VERSION` as "no usable prior state" (return `[]` / `None`) without invoking `_migrate` — lower means the owner hasn't migrated the file yet; higher means the reading plugin is lagging behind the owner mid-rollout and degrades safely instead of wedging until upgraded (per `coding-policy: stateful-artifacts`, Cross-Pipeline Schema Bumps). Corrupt JSON, a missing/non-int `schema_version`, or a missing required field at the current schema still raises `StateError` from the snapshot path. Only the owner skill (`flight-assist`, this plugin, via `state.py:_migrate`) migrates.

Migrations chain: `state.py:_migrate` steps a record through every intermediate version in one call (a v1 record runs v1→v2→v3 before returning), so an old file lands at the current version on its first owner-side read.

### v1 → v2

Per-flight state: `phase_markers` gains `connection_at_risk_fired: false`. The owner-side migration in `state.py:_migrate` adds the missing key on first read and rewrites the file at v2. Config and active-flights files have no shape change at v2 — they receive a schema_version bump only.

### v2 → v3

Per-flight state: gains the `calendar_events` map (empty `{}` on migration). The owner-side migration in `state.py:_migrate` adds the missing key on first read — scoped by the `flight-<id>.json` filename, not by payload contents, so a config/active-flights file (or any future record that happens to carry a `flight_id` key) is never given this per-flight-only field — and rewrites the file at v3. Config and active-flights files have no shape change at v3 — they receive a schema_version bump only.

### v3 → v4

Config: gains two optional calendar-reconcile fields, `byair_calendar_name` and `byair_calendar_id` (see `config.json` above). Both are optional and absent-tolerant, so there is no shape to add on migration — the owner-side `state.py:_migrate` only bumps the `schema_version`. Per-flight and active-flights files likewise have no shape change at v4 — schema_version bump only.

### v4 → v5

Config: gains five optional airport-clearance fields, `airport_clearance_domestic_minutes`, `airport_clearance_international_minutes`, `airport_post_arrival_domestic_minutes`, `airport_post_arrival_intl_us_minutes`, and `airport_post_arrival_intl_abroad_minutes` (see `config.json` above). All optional and absent-tolerant, so there is no shape to add on migration — the owner-side `state.py:_migrate` only bumps the `schema_version`. Per-flight and active-flights files likewise have no shape change at v5 — schema_version bump only.

### v5 → v6

Per-flight state: `phase_markers` gains `gate_assignment_fired: false`. The owner-side migration in `state.py:_migrate` adds the missing key on first read — scoped to the `flight-<id>.json` files — and rewrites the file at v6. Config and active-flights files have no shape change at v6 — they receive a schema_version bump only.

### v6 → v7

Per-flight state: `last_snapshot` gains the resolved airport slice (`dep_airport_code`, `dep_airport_name`, `arr_airport_code`, `arr_airport_name`) and its `code` is realigned to the marketing designator (#159). `last_snapshot` is a byair-owned, rebuilt-each-poll slice whose fields are all optional and absent-tolerant, so there is no shape to backfill on migration — the owner-side `state.py:_migrate` only bumps the `schema_version`, and the next precheck poll repopulates the snapshot. Config and active-flights files have no shape change at v7 — they receive a schema_version bump only.

### v7 → v8

Config gains optional `ev_planning` owned by `ev_preferences.py`; its complete nested schema-1 shape and preservation contract are defined under `config.json` above. Old config, active-flight index and per-flight fields are preserved; absence adds no mapping, estimate or vehicle authority. All owner readers/writers co-ship. The shared config reader carries EV input without interpreting it; drive-engine and its preference intake validate it strictly. An invalid/future nested preference does not interrupt flight-alert polling or get silently downgraded.

### v8 → v9

Per-flight records gain optional `traffic_recheck` metadata. The owner bumps the version on first read without backfilling it, so the first eligible poll still queries Maps. The active-flight index changes version only. Config’s independent 8→9 migration adds the optional venue-radius setting described above.

## Bump Procedure

When adding or renaming a field:

1. Bump the affected artifact’s version in `state.py` (`CONFIG_SCHEMA_VERSION` for config) and document the new shape in this file
2. Add migration logic to `state.py` that reads old `schema_version` and rewrites the upgraded shape via the owner-skill code path (the precheck, the agent on wake, sync-tripit — every entry point that uses `read_flight_state` from inside `flight-assist`)
3. Non-owner reader skills (other plugins, future cross-plugin composition) call `read_active_flights_snapshot` / `read_flight_state_snapshot` instead of the owner-side helpers; the snapshot readers treat any mismatched `schema_version` as "no usable prior state" and return without rewriting. Migration happens exclusively on the owner-skill's next read
4. CHANGELOG entry describing the version bump and the owner-side migration path — an un-headed `### ` block at the top of `CHANGELOG.md`; the publish stamp step adds the `## <version> — <date>` heading (no `## Unreleased` section — that heading is forbidden per `coding-policy: context-artifacts` CHANGELOG Hygiene)

## Calendar-as-State: Airport Drive Blocks

A created airport drive block has no local record — the calendar event itself IS the state (Epic #59 §4, same design as drive-planner's meeting blocks but a self-contained sibling codec; see `#90`). The recheck poll re-fetches the near-term window by a direct API call and reads each of its own blocks back off the event. There is no `airport-blocks.json`. Owned by `airport_block.py` (`build_block_args` / `build_description` write, `parse_block` reads). This `BLOCK_SCHEMA_VERSION` is **distinct from** the on-disk `STATE_SCHEMA_VERSION` above — a separate, calendar-carried record with its own version line.

All state lives in the event **`description`**. The Composio v3 toolkit this plugin shipped on exposed NO writable `extendedProperties`, which forced the choice; the native Calendar API it now speaks (nanoclaw#638) does expose `extendedProperties.private`, but every deployed event already carries its state in the description, so moving is a migration in its own right, not a side effect of the transport swap. The description carries three parts:

- the human line `Drive: → <CODE> (<flight>)` (to_airport) or `Drive: <CODE> → home` (from_airport);
- the self-marker `[flight-assist:flight=<id>:dir=<to_airport|from_airport>]` — recognizes flight-assist's own airport blocks for idempotent create; pinned against the codec's marker regex by a test;
- a `<!--fadrive:{...}-->` JSON comment (compact, hidden in most calendar UIs) with the machine state. The prefix is `fadrive`, **not** `fa`: historically flight-assist's `calendar_tags.py` read `<!--fa:{...}-->` boarding/flight event tags, so the airport drive block carries its own prefix to avoid matching those. #200 dropped that description reader (those tags live in `extendedProperties.private` now); the distinct prefix is retained:

| state key | meaning |
|-----------|---------|
| `schema_version` | record schema version (`BLOCK_SCHEMA_VERSION`, currently `1`) — spelled out per `coding-policy: stateful-artifacts`, which requires every record to carry an auditable `schema_version` field by that name; the remaining keys stay abbreviated for description compactness |
| `b` | routed drive seconds captured at creation (recheck baseline) |
| `a` | anchor timestamp, ISO-8601 — for `to_airport` the be-at-the-airport DEADLINE (`dep − clearance`); for `from_airport` the earliest the drive home can START (`actual_arr + post_arrival_delay`) |
| `o` / `d` | the routed leg endpoints (the poll re-routes exactly this pair) |
| `al` | comma-joined record of alerts already pushed — `growth` and/or `leave_now` — so a later poll never re-pings the same condition |

The served `flight_id` and leg `direction` come from the marker; the block's start/end carry the times (CREATE uses native nested `start` / `end` objects, each naming the airport's IANA zone in `timeZone`).

Writer / reader contract:

- **Writer** — flight-assist creates blocks via the calendar-reconcile path (idempotent: finds an existing marker first, never double-books). When an alert fires, the recheck poll rebuilds the full `description` with only `al` updated and applies it via a partial events.patch AFTER the send. `build_block_args` / `build_description` are the single source of the description format for both create and the suppression patch.
- **Reader** — the recheck poll calls `parse_block(event)`; a non-block or malformed event yields `None` (never raises), so one bad event can't abort the poll.

Migration (per `coding-policy: stateful-artifacts`):

- `schema_version` `1` is the initial version; no migration exists yet, so `parse_block` accepts **only the exact current version**. A record that is **missing** `schema_version`, carries a **non-int**, or differs from the current version in **either** direction — **older** or newer — all parse to `None` (no-usable-prior-state, the safe non-disruptive fallback). v1 is the first version with no pre-version legacy records, so accepting an older integer as "current" would silently trust an unmigrated shape — hence exact-match. When a future shape bumps the version, add the owner-side v1→vN upgrade in `parse_block` and widen acceptance to include the migratable older versions.

Tolerance:

- A block whose state is missing or malformed (no marker, unparseable JSON, unparseable baseline / anchor, empty endpoints, unknown direction, missing event id) parses to `None` and is treated as "not a block I recheck" — never raised on.
- The API fetch / create / find / patch go through `google_calendar_client` — the native Calendar REST API, brokered by OneCLI's gateway (nanoclaw#638).


## Notification delivery store

`flight-assist` owns `notifications.json` and its `notifications.lock` in the state directory. The owner library is `skills/flight-assist/notification_delivery.py`; only its transaction API writes this artifact. Its schema version is independent of the per-flight family.

All root and notice fields below are required; omitted fields have no defaults in an existing file. A missing file is first-run state with version 3, sequence 0 and an empty notices map. The library owns validation, bounds and retry timing.

| Root field | Type and meaning |
|---|---|
| `schema_version` | Plain integer `3`, never a boolean; independent of the per-flight schema |
| `sequence` | Nonnegative integer; the owner increments it for each new or replacement observation and retains it when pruning |
| `notices` | JSON object keyed by the notice's 64-character lowercase hex `notice_digest`; empty on first run; at most 2,048 entries |

| Notice field | Type, presence and meaning |
|---|---|
| `schema_version` | Plain integer `3`, required on every row |
| `id` | Required 32-character lowercase hex string; first 32 characters of SHA-256 over the canonical JSON `[sequence, notice_digest, event]`; an exact acknowledgement identity, not independent proof of a send |
| `notice_digest` | Required 64-character lowercase SHA-256 hex string matching the map key; hashes `[flight_id, marker]` for a phase, otherwise `[flight_id, prior_poll, event]`. This is a derived notification identity. The explicit name prevents generic secret scanners from classifying the former `key` field as an API credential. |
| `sequence` | Required positive integer no greater than the root sequence; identifies this observation's insertion or replacement order |
| `prior_poll` | Required string or null; opaque source-poll identity used verbatim in delta deduplication, normally a `last_polled_at` RFC 3339 value. Single-flight events use the prior snapshot's poll; derived connection events use the downstream record's current poll. Null means no source-poll identity was available, including a first observation; it is not interpreted as a clock |
| `flight_id` | Required integer or null; byAir flight ID for flight-specific observations. Null denotes an observation without an associated flight; the current poll owner offers flight IDs only |
| `event` | Required finite JSON object with a string `reason`, following the applicable flight-event shape in `skills/flight-assist/references/event-payloads.md`. It contains event data, without the outer `flight_id`/`notification_id` wrapper or composed message text; canonical encoded size is at most 8,192 bytes |
| `marker` | Required string or null; exact reason-to-gate mapping below. Null means an observation rather than a once-per-flight phase gate |
| `expires_at` | Required timezone-aware RFC 3339 string; owner serialization uses UTC. Pending observations at or beyond this deadline are pruned; confirmed receipts remain while their flight is active. The poll caller normally uses two hours, day-before uses departure, and arrival/carousel notices are capped at arrival plus two hours |
| `retry_at` | Required timezone-aware RFC 3339 string or null; null means no attempt has been emitted and the observation is immediately eligible subject to freshness/expiry. Emitting an attempt sets now plus 300 seconds; an unexpired replacement retains that deadline |
| `confirmed_at` | Required timezone-aware RFC 3339 string or null; null means no acknowledged successful send. Exact-ID acknowledgement sets the owner's confirmation clock; repeated acknowledgement preserves the original value |

Canonical JSON uses sorted keys, compact separators and UTF-8 without nonfinite numbers. The store is bounded to 4,214,784 bytes: 4 MiB plus 10 bytes for each of the 2,048 notices, the bound schema-3 journals were written under. The store validates row shape, identity binding, timestamp formats and bounds; event consumers follow the referenced per-reason payload contract.

| Event reason | `marker` value |
|---|---|
| `day_before` | `day_before_fired` |
| `time_to_leave` | `time_to_leave_fired` |
| `boarding_started` | `boarding_fired` |
| `arrival_logistics` | `arrival_logistics_fired` |
| `connection_at_risk` | `connection_at_risk_fired` |
| `gate_assignment` | `gate_assignment_fired` |
| Other documented flight observations | null |

The precheck persists notices before advancing their flight snapshots. A due attempt changes only its retry deadline. A failed send leaves it unconfirmed. A changed pending phase or mutable observation gets a fresh ID and retains its retry deadline; acknowledging the older ID cannot consume its replacement. Mutable observations are inbound estimates, departure shifts, carousels and each side's gate. Retries refresh these from live data even inside the wake detector's delta tolerance. Departure shifts retain their original undelivered baseline; a fully recovered shift or gate move is discarded without creating a receipt. Retried predictions and retractions match the exact refreshed estimate. An already-confirmed observation remains consumed. Notices for inactive flights and expired pending notices are removed before new observations; confirmed phase receipts remain while that flight is active. A failed or deferred live poll cannot surface its queued notice.

The precheck renders each due notice from its template (`notices.py`), sends it through the host (`host_send.py`) and confirms only the IDs the host reports sent (#370). The model takes no part in delivery. A notice the host does not confirm stays pending and is offered again after its retry deadline. Delivery is at least once: a host that sends but whose reply is lost produces a later duplicate.

The store takes the stateful-artifacts gate-store exception. Unknown versions, malformed records and unreadable files refuse with a repair diagnostic; they never become an empty store. Version 3 is the only accepted version; versions 1 and 2 were migrated in production before this reader shipped. Missing state is first-run state. The precheck is the only reader and writer.

The notice store was introduced without changing the then-current per-flight schema (v8) or its gate values. The current per-flight schema is v9. Existing true flags remain consumed legacy attempts; the notice store creates no synthetic receipts and replays no historical alerts. New flags advance only from confirmed entries in the store. The flags alone remain insufficient evidence that an old notification was delivered.
