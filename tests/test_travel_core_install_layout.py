"""The booking writer imports its co-installed core, not another layout."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[1] / "skills"


@pytest.mark.parametrize("prefix", ["", "tessl__", "acr__jbaruch__nanoclaw-travel__"])
def test_booking_writer_uses_same_channel_core(tmp_path, prefix):
    script = tmp_path / f"{prefix}check-travel-bookings/scripts/build-travel-db.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(SKILLS / "check-travel-bookings/scripts/build-travel-db.py", script)
    core = tmp_path / f"{prefix}travel-core"
    core.mkdir()
    shutil.copyfile(SKILLS / "travel-core/trip_key.py", core / "trip_key.py")
    command = [
        sys.executable,
        "-I",
        "-c",
        "import runpy, sys; print(runpy.run_path(sys.argv[1])['_TRAVEL_CORE'])",
        str(script),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == str(core)
    core.rename(tmp_path / ("travel-core" if prefix else "tessl__travel-core"))
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "same channel" in result.stderr
