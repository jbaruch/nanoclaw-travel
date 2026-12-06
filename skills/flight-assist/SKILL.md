---
name: flight-assist
description: Flight assist for tracked flights. Its precheck polls byAir every 2 minutes, sends templated flight notices (delay, gate change, cancellation, boarding, connection risk, inbound delay, time to leave, baggage carousel, day-before check, arrival logistics) through the host itself, and reconciles the managed calendar events. The model is never woken for a notice. Use to configure or diagnose the plugin — 'diagnose flight-assist', 'set flight-assist home base', 'configure flight-assist', 'why didn't I get a flight notice'.
cadence: "*/2 * * * *"
# agentModel renewal: no scanner tracks this pin. Re-check it on each new Claude model release and bump it in its own PR.

agentModel: "claude-haiku-5-5"
script: "precheck.py"
precheck_timeout_ms: 75000
---

# Flight Assist

This skill is an action router — pick the step that matches the user's intent and execute only that step. Do not run other steps; do not parallelize.

Resolve each root named in the commands to the directory containing that skill’s loaded `SKILL.md`. `TRAVEL_SKILL_ROOT` is this skill. Replace the root placeholders with their verified absolute paths and keep the quotes. Co-installed skills must come from the same channel. Report a missing skill or script instead of substituting another copy.

Available actions:
- Diagnose env (verify byAir + Google Maps credentials)
- Set home base (record the user's home address for time-to-leave)
- Explain a missing notice (read the precheck's delivery result)

Before composing relative-date wording in a flight-assist surface, read
`references/operator-local-tz-phrasing.md` in full, relative to this installed
skill. Missing or unreadable content stops that composition.

## Step 1 — Diagnose env

Run the co-shipped env-presence check:

```bash
python3 "${TRAVEL_SKILL_ROOT}/scripts/check-env.py"
```

The script reads `BYAIR_MCP_URL` and `GOOGLE_MAPS_API_KEY`, prints single-line JSON on stdout, exits 0.

Parse the JSON. All `true`: emit `flight-assist credentials present`. Any `false`: emit one line per missing variable:

- `BYAIR_MCP_URL missing. Add personal MCP link from https://byairapp.com/mcp/ to OneCLI vault and restart container.`
- `GOOGLE_MAPS_API_KEY missing. Create a Maps API key at https://console.cloud.google.com/apis/credentials, enable Distance Matrix, and add to OneCLI vault.`
Calendar access has no flag: OneCLI's gateway injects the Google OAuth Bearer on the wire, so no credential lives in this container and no env var gates it (nanoclaw#638). For calendar-write diagnostics, use the existing result or the explicit rerun described in [Step 3](#step-3--explain-a-missing-notice).

Finish here.

## Step 2 — Set home base

When the user provides their home address (e.g., "set my home base to 1 Infinite Loop, Cupertino, CA"), persist it to the plugin-wide config with `set-home-base.py`. The precheck resolves the routing origin through `state.py:resolve_live_origin` and `trip_origin.py:resolve_effective_home`. The configured home is not an override.

```bash
python3 "${TRAVEL_SKILL_ROOT}/scripts/set-home-base.py" "<address from user>"
```

The script writes the address to `/workspace/state/flight-assist/config.json` (atomic, idempotent), preserves any other config keys, and prints `{"home_address": "..."}` to stdout. Exit 0 on success, exit 2 on usage/validation failure.

Emit one confirmation line to the user: `Home base set: <address>`. Finish here.

## Step 3 — Explain a missing notice

The precheck renders and sends notices through the host itself (#370). Ask the operator for the scheduled run result covering the reported time. An unavailable result is not evidence that nothing fired.

Match the reason and integer `data.events[].flight_id` using the [event payload reference](references/event-payloads.md). A `null` ID is source-level and has no flight state to read. If the result does not identify the flight, ask for the integer byAir ID. Never use an airline flight number as that ID.

To see a candidate's current state, substitute the integer ID:

```bash
python3 "${TRAVEL_SKILL_ROOT}/scripts/get-flight-state.py" <flight_id>
```

Parse stdout even on exit 0. A JSON `error` means no state exists for that ID. Exit 2 reports usage or an invalid ID on stderr, so correct the argument. Other failures are state-read failures to report, not proof that the flight is missing.

For delivery, match `notification_id` against `send_failed` in the operator-supplied result. The run's `sent` is a message count, not proof for a particular notice. Check later supplied run results before calling a failed send still pending. An unconfirmed notice is offered again after its retry deadline until expiry. Report what the evidence supports and say when delivery cannot be determined. Never send a flight notice yourself.

Check the logged `reconcile` status first. Run the following only if the operator asks to apply reconciliation again. It can write Calendar and flight state and has no dry-run flag:

```bash
python3 "${TRAVEL_SKILL_ROOT}/scripts/reconcile.py"
```

Parse stdout and check the exit status. Exit 0 with `no_calendar` or `no_flights` means no Calendar operations were applied. With `ok`, report any entries in `failed` even though the process exited 0. Exit 1 with `status: error` identifies `gateway` (OneCLI did not authenticate), `tier` (Google access is restricted), or `state` (unreadable on-disk state). If no summary is available, report the failure from stderr.

For a semantic dry run, use only the supplied run result. Report its recorded delivery and reconcile evidence without predicting new Calendar operations. Do not invoke any helper or send or write anything. Finish here.
