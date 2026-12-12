"""Focused persistence tests for Flight Assist's private Maps gate."""

from __future__ import annotations

import json
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "flight-assist"))

import maps_quota  # noqa: E402
from maps_quota import MapsQuotaStore, QuotaError, QuotaRow  # noqa: E402
from notification_delivery import notification_store  # noqa: E402

NOW = datetime(2026, 5, 18, 15, 54, tzinfo=UTC)
SIGNATURE = "a" * 64


@pytest.fixture
def quota_path(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHT_ASSIST_STATE_DIR", str(tmp_path))
    return tmp_path / "maps-quota.json"


def _row() -> QuotaRow:
    return {
        "schema_version": 2,
        "signature": SIGNATURE,
        "deadlines": {"google": (NOW + timedelta(minutes=5)).isoformat()},
    }


def test_absent_then_private_round_trip(quota_path):
    with notification_store(now_utc=NOW):
        quota = MapsQuotaStore.load()
        assert quota.get(1, now_utc=NOW) is None
        quota.prune(now_utc=NOW, active_ids={1})
        assert not quota_path.exists()
        quota.update(1, _row())
    assert stat.S_IMODE(quota_path.stat().st_mode) == 0o600
    assert json.loads(quota_path.read_bytes()) == {"schema_version": 2, "flights": {"1": _row()}}
    with notification_store(now_utc=NOW):
        assert MapsQuotaStore.load().get(1, now_utc=NOW) == _row()


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"\xff",
        b'{"schema_version":3,"flights":{}}',
        b'{"schema_version":true,"flights":{}}',
        b'{"schema_version":1,"flights":{},"flights":{}}',
    ],
)
def test_present_invalid_store_is_not_empty_or_rewritten(quota_path, raw):
    quota_path.write_bytes(raw)
    quota_path.chmod(0o600)
    with notification_store(now_utc=NOW):
        with pytest.raises(QuotaError, match=r"Restore a readable schema-1 or schema-2 quota file"):
            MapsQuotaStore.load()
    assert quota_path.read_bytes() == raw


def test_quota_file_owned_by_another_uid_is_rejected(quota_path, monkeypatch):
    raw = b'{"schema_version":1,"flights":{}}'
    quota_path.write_bytes(raw)
    quota_path.chmod(0o600)
    other_uid = quota_path.stat().st_uid + 1
    with notification_store(now_utc=NOW):
        monkeypatch.setattr(maps_quota.os, "geteuid", lambda: other_uid)
        with pytest.raises(
            QuotaError, match="Expected quota file owner to match the effective UID"
        ):
            MapsQuotaStore.load()
    assert quota_path.read_bytes() == raw


@pytest.mark.parametrize(
    "row_extras",
    [
        pytest.param(None, id="missing-row-version"),
        pytest.param({"schema_version": 3}, id="unsupported-row-version"),
        pytest.param({"schema_version": True}, id="boolean-row-version"),
        pytest.param({"schema_version": 1.0}, id="float-row-version"),
        pytest.param({"schema_version": "1"}, id="string-row-version"),
        {"signature": "some address"},
        {"deadlines": {"other-provider": "2026-05-18T15:59:00Z"}},
        {"deadlines": {"google": "2026-05-18T15:59:00"}},
        {"deadlines": {"google": "2026-02-31T15:59:00Z"}},
        {"hint": {"kind": "failed_probe", "provider": "tomtom"}},
        {"not_before": "2026-05-18T15:59:00Z"},
    ],
)
def test_read_and_write_validate_the_whole_row(quota_path, row_extras):
    invalid = dict(_row())
    if row_extras is None:
        del invalid["schema_version"]
    else:
        invalid.update(row_extras)
    with notification_store(now_utc=NOW):
        with pytest.raises(QuotaError, match="Cannot save"):
            MapsQuotaStore.load().update(1, cast(QuotaRow, invalid))
        assert not quota_path.exists()
        quota_path.write_text(json.dumps({"schema_version": 2, "flights": {"1": invalid}}))
        quota_path.chmod(0o600)
        with pytest.raises(QuotaError, match="Cannot load"):
            MapsQuotaStore.load()


def test_non_file_is_not_empty(quota_path):
    quota_path.mkdir()
    with notification_store(now_utc=NOW):
        with pytest.raises(QuotaError, match="regular quota file"):
            MapsQuotaStore.load()


def test_prune_drops_expired_provider_hint_expired_row_and_inactive_id(quota_path):
    with notification_store(now_utc=NOW):
        quota = MapsQuotaStore.load()
        mixed = _row()
        mixed["deadlines"]["tomtom"] = (NOW + timedelta(minutes=10)).isoformat()
        mixed["hint"] = {"kind": "failed_probe", "provider": "google"}
        quota.update(1, mixed)
        quota.update(2, _row())
        quota.update(3, mixed)
    later = NOW + timedelta(minutes=5)
    with notification_store(now_utc=later):
        quota = MapsQuotaStore.load()
        quota.prune(now_utc=later, active_ids={1, 2})
        assert quota.get(1, now_utc=NOW) == {
            "schema_version": 2,
            "signature": SIGNATURE,
            "deadlines": {"tomtom": mixed["deadlines"]["tomtom"]},
        }
        assert quota.get(2, now_utc=NOW) is None
        assert quota.get(3, now_utc=NOW) is None
        assert MapsQuotaStore.load().get(1, now_utc=NOW) == quota.get(1, now_utc=NOW)


def test_failed_atomic_replace_keeps_previous_bytes_and_cleans_temp(quota_path, monkeypatch):
    def fail_replace(source, destination):
        assert Path(source).is_file()
        assert destination == quota_path
        raise PermissionError("injected replace failure")

    with notification_store(now_utc=NOW):
        quota = MapsQuotaStore.load()
        quota.update(1, _row())
        original = quota_path.read_bytes()
        monkeypatch.setattr(maps_quota.os, "replace", fail_replace)
        with pytest.raises(QuotaError, match="Check quota file and directory access"):
            quota.update(1, None)
        assert not quota.available
        assert quota.get(1, now_utc=NOW) == _row()
    assert quota_path.read_bytes() == original
    assert list(quota_path.parent.glob(".maps-quota-*")) == []


@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), SystemExit(23)])
def test_interrupted_replace_propagates_and_cleans_temp(quota_path, monkeypatch, interruption):
    def interrupt_replace(source, destination):
        assert Path(source).is_file()
        assert destination == quota_path
        raise interruption

    with notification_store(now_utc=NOW):
        quota = MapsQuotaStore.load()
        quota.update(1, _row())
        original = quota_path.read_bytes()
        monkeypatch.setattr(maps_quota.os, "replace", interrupt_replace)
        with pytest.raises(type(interruption)) as raised:
            quota.update(1, None)
        assert raised.value is interruption
        assert quota.get(1, now_utc=NOW) == _row()
    assert quota_path.read_bytes() == original
    assert list(quota_path.parent.glob(".maps-quota-*")) == []
