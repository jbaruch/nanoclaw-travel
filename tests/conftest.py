import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, relpath: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relpath)
    assert spec is not None and spec.loader is not None, (
        f"failed to locate {relpath} for fixture {name}"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def build_travel_db(tmp_path, monkeypatch):
    """Load check-travel-bookings/scripts/build-travel-db.py with
    SCHEDULE_PATH + DB_PATH redirected at tmp_path. Returned tuple is
    (module, schedule_path, db_path)."""
    schedule_path = tmp_path / "travel-schedule.json"
    db_path = tmp_path / "travel-db.json"
    module = _load(
        "build_travel_db_under_test",
        "skills/check-travel-bookings/scripts/build-travel-db.py",
    )
    monkeypatch.setattr(module, "SCHEDULE_PATH", str(schedule_path))
    monkeypatch.setattr(module, "DB_PATH", str(db_path))
    return module, schedule_path, db_path


@pytest.fixture
def detect_new_trips(tmp_path, monkeypatch):
    """Load nightly-travel-sync/scripts/detect-new-trips.py with
    DB_PATH + SEEN_PATH redirected at tmp_path. Returned tuple is
    (module, db_path, seen_path) — neither file is created so callers
    choose between absent / present. Freeze `module.date` for
    future-scoping determinism (see build-travel-db.py tests)."""
    db_path = tmp_path / "travel-db.json"
    seen_path = tmp_path / "travel-trips-seen.json"
    module = _load(
        "detect_new_trips_under_test",
        "skills/nightly-travel-sync/scripts/detect-new-trips.py",
    )
    monkeypatch.setattr(module, "DB_PATH", str(db_path))
    monkeypatch.setattr(module, "SEEN_PATH", str(seen_path))
    return module, db_path, seen_path


@pytest.fixture
def check_lodging_locations(tmp_path, monkeypatch):
    """Load check-travel-bookings/scripts/check-lodging-locations.py with
    `SCHEDULE_PATH` redirected at tmp_path. Returned tuple is
    (module, schedule_path) — the file is NOT created so callers choose
    absent / present."""
    schedule_path = tmp_path / "travel-schedule.json"
    module = _load(
        "check_lodging_locations_under_test",
        "skills/check-travel-bookings/scripts/check-lodging-locations.py",
    )
    monkeypatch.setattr(module, "SCHEDULE_PATH", str(schedule_path))
    return module, schedule_path


@pytest.fixture
def check_travel_bookings(tmp_path, monkeypatch):
    """Load check-travel-bookings/scripts/check-travel-bookings.py
    with `DB_PATH` and `STATE_PATH` redirected at tmp_path. Returned
    tuple is (module, db_path, state_path) — neither file is created
    so callers choose between absent / present."""
    db_path = tmp_path / "travel-db.json"
    state_path = tmp_path / "travel-booking-state.json"
    module = _load(
        "check_travel_bookings_under_test",
        "skills/check-travel-bookings/scripts/check-travel-bookings.py",
    )
    monkeypatch.setattr(module, "DB_PATH", str(db_path))
    monkeypatch.setattr(module, "STATE_PATH", str(state_path))
    # The drive engine's verdict store lives in its own state dir; point the
    # cross-skill read at tmp_path too, so no test reads the deployed file.
    monkeypatch.setenv("DRIVE_PLANNER_STATE_DIR", str(tmp_path))
    # Same for the trusted profile behind the home-metro skip (#271): point it
    # at a tmp_path file that is NOT created, so the default is "no home metro
    # configured" and only tests that write it exercise the suppression.
    monkeypatch.setenv("USER_PROFILE_PATH", str(tmp_path / "user_profile.md"))
    return module, db_path, state_path


# --- nightly-travel-sync fixtures (jbaruch/nanoclaw-admin#318) -----------
#
# The travel-source scripts (refresh-travel-schedule, filter-tripit-
# bookings, check-travel-freshness) + their tests moved here from
# `nanoclaw-admin/skills/nightly-external-sync` to finish the #299
# reader-without-writer split: flight-assist now owns the writers of
# the travel-schedule.json / travel-db.json data it consumes.


@pytest.fixture
def refresh_travel_schedule(tmp_path, monkeypatch):
    """Load nightly-travel-sync/scripts/refresh-travel-schedule.py with
    URL_PATH and OUTPUT_PATH redirected at tmp_path. Returned tuple is
    (module, url_path, output_path) — neither file is created so
    callers can choose between 'present' (write content) and 'absent'.

    The script fetches an ICS feed via `urllib.request.urlopen`; tests
    patch the global `urllib.request.urlopen` to avoid network I/O.
    """
    url_path = tmp_path / "tripit-url.txt"
    output_path = tmp_path / "travel-schedule.json"
    module = _load(
        "refresh_travel_schedule_under_test",
        "skills/nightly-travel-sync/scripts/refresh-travel-schedule.py",
    )
    monkeypatch.setattr(module, "URL_PATH", str(url_path))
    monkeypatch.setattr(module, "OUTPUT_PATH", str(output_path))
    return module, url_path, output_path


@pytest.fixture
def check_travel_freshness(tmp_path, monkeypatch):
    """Load nightly-travel-sync/scripts/check-travel-freshness.py with
    SCHEDULE_PATH redirected at a tmp_path-rooted file. Returned tuple
    is (module, schedule_path) — the file is NOT created so callers
    exercise both 'missing' and 'present-with-mtime' branches."""
    import pathlib

    schedule_path = tmp_path / "travel-schedule.json"
    module = _load(
        "check_travel_freshness_under_test",
        "skills/nightly-travel-sync/scripts/check-travel-freshness.py",
    )
    monkeypatch.setattr(module, "SCHEDULE_PATH", pathlib.Path(schedule_path))
    return module, schedule_path


@pytest.fixture
def nightly_travel_sync_precheck(tmp_path):
    """Load nightly-travel-sync/precheck.py. Returned tuple is
    (module, db_path) — `db_path` is a tmp_path-rooted Path that is NOT
    created so callers exercise the missing / fresh / stale branches by
    creating it and setting its mtime, then calling
    `module.decide(now, db_path)`."""
    db_path = tmp_path / "travel-db.json"
    module = _load(
        "nightly_travel_sync_precheck_under_test",
        "skills/nightly-travel-sync/precheck.py",
    )
    return module, db_path


@pytest.fixture(autouse=True)
def _no_cross_sweep_route_cache(request, monkeypatch):
    """Sweep tests assert per-sweep routing, so the cross-sweep route cache
    (#437) starts empty and is never written unless a test opts in with
    `@pytest.mark.route_cache`."""
    if request.node.get_closest_marker("route_cache"):
        return
    drive_engine = str(REPO_ROOT / "skills" / "drive-engine")
    if drive_engine not in sys.path:
        sys.path.insert(0, drive_engine)
    import route_cache

    monkeypatch.setattr(route_cache, "load_routes", lambda: {})
    monkeypatch.setattr(route_cache, "store_routes", lambda routes, *, now: None)
