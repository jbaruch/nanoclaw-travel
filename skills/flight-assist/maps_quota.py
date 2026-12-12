"""Private Maps admission state. Only precheck uses it, under notifications.lock."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from maps_client import MapsProvider
from maps_daily import PACIFIC
from state import state_dir

_FILENAME = "maps-quota.json"
QUOTA_SCHEMA_VERSION: Literal[2] = 2
MAPS_QUOTA_HOLD = timedelta(minutes=30)
_MAX_ROWS = 2048
_MAX_BYTES = 768 * 1024
_PROVIDERS = ("google", "tomtom")
_DEADLINE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", re.ASCII)


class QuotaError(Exception):
    """Quota state is unavailable, not an empty admission gate."""


class QuotaHint(TypedDict):
    kind: Literal["quota_refusal", "failed_probe"]
    provider: MapsProvider


class QuotaRow(TypedDict):
    schema_version: Literal[1, 2]
    signature: str
    deadlines: dict[MapsProvider, str]
    hint: NotRequired[QuotaHint]


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate quota store key.")
        result[key] = value
    return result


def _validated_rows(data: object) -> dict[str, QuotaRow]:
    if not isinstance(data, dict) or set(data) != {"schema_version", "flights"}:
        raise ValueError("Invalid quota store shape.")
    if type(data["schema_version"]) is not int or data["schema_version"] not in (
        1,
        QUOTA_SCHEMA_VERSION,
    ):
        raise ValueError("Unsupported quota store version (expected 1 or 2).")
    rows = data["flights"]
    if not isinstance(rows, dict) or len(rows) > _MAX_ROWS:
        raise ValueError("Invalid quota store flight collection.")
    for key, row in rows.items():
        if not isinstance(key, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", key):
            raise ValueError("Invalid quota store flight ID.")
        if not isinstance(row, dict) or set(row) not in (
            {"schema_version", "signature", "deadlines"},
            {"schema_version", "signature", "deadlines", "hint"},
        ):
            raise ValueError("Invalid quota store flight record.")
        if type(row["schema_version"]) is not int or row["schema_version"] not in (
            1,
            data["schema_version"],
        ):
            raise ValueError("Unsupported quota store flight record version.")
        signature = row["signature"]
        if not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature):
            raise ValueError("Invalid quota store route signature.")
        deadlines = row["deadlines"]
        if not isinstance(deadlines, dict) or not deadlines or set(deadlines) - set(_PROVIDERS):
            raise ValueError("Invalid quota store providers.")
        for value in deadlines.values():
            if not isinstance(value, str) or not _DEADLINE.fullmatch(value):
                raise ValueError("Invalid quota store UTC deadline.")
            try:
                datetime.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("Invalid quota store UTC deadline.") from exc
        if "hint" in row:
            hint = row["hint"]
            if (
                not isinstance(hint, dict)
                or set(hint) != {"kind", "provider"}
                or hint["kind"] not in ("quota_refusal", "failed_probe")
                or hint["provider"] not in _PROVIDERS
                or hint["provider"] not in deadlines
            ):
                raise ValueError("Invalid quota store recovery hint.")
    return rows


def next_pacific_midnight(at: datetime) -> datetime:
    tomorrow = at.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, tzinfo=PACIFIC).astimezone(UTC)


def _active_row(row: QuotaRow, now_utc: datetime) -> QuotaRow | None:
    deadlines: dict[MapsProvider, str] = {}
    for provider, raw in row["deadlines"].items():
        deadline = datetime.fromisoformat(raw)
        if deadline <= now_utc:
            continue
        if provider == "google":
            cap_from = now_utc
            if row["schema_version"] == 1:
                # Legacy rows lack a refusal time. Use the earliest possible
                # refusal so an ambiguous deadline cannot extend yesterday's hold.
                cap_from = min(cap_from, deadline - MAPS_QUOTA_HOLD)
            deadline = min(deadline, next_pacific_midnight(cap_from))
            if deadline <= now_utc:
                continue
            raw = deadline.isoformat()
        deadlines[provider] = raw
    if not deadlines:
        return None
    kept: QuotaRow = {
        "schema_version": QUOTA_SCHEMA_VERSION,
        "signature": row["signature"],
        "deadlines": deadlines,
    }
    if (hint := row.get("hint")) and hint["provider"] in deadlines:
        kept["hint"] = hint
    return kept


class MapsQuotaStore:
    """Read, prune and save while the caller holds the precheck cycle lock."""

    def __init__(self, path: Path, rows: dict[str, QuotaRow]) -> None:
        self.path = path
        self._rows = rows
        self.available = True

    @classmethod
    def load(cls) -> MapsQuotaStore:
        path = state_dir() / _FILENAME
        try:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                return cls(path, {})
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Expected a regular quota file.")
                if info.st_uid != os.geteuid():
                    raise ValueError("Expected quota file owner to match the effective UID.")
                if stat.S_IMODE(info.st_mode) != 0o600:
                    raise ValueError("Expected quota file mode 0600.")
                with os.fdopen(fd, "rb", closefd=False) as source:
                    raw = source.read(_MAX_BYTES + 1)
            finally:
                os.close(fd)
            if len(raw) > _MAX_BYTES:
                raise ValueError("Oversized quota store.")
            rows = _validated_rows(json.loads(raw, object_pairs_hook=_unique_keys))
        except (OSError, ValueError, RecursionError) as error:
            raise QuotaError(
                f"Cannot load {path} ({error}). Restore a readable schema-1 or schema-2 quota file."
            ) from error
        return cls(path, rows)

    def get(self, flight_id: int, *, now_utc: datetime) -> QuotaRow | None:
        row = self._rows.get(str(flight_id))
        return _active_row(row, now_utc) if row is not None else None

    def prune(self, *, now_utc: datetime, active_ids: set[int]) -> None:
        updated = {
            str(flight_id): row
            for flight_id in active_ids
            if (row := self.get(flight_id, now_utc=now_utc)) is not None
        }
        self._save(updated)

    def update(self, flight_id: int, row: QuotaRow | None) -> None:
        updated = dict(self._rows)
        if row is None:
            updated.pop(str(flight_id), None)
        else:
            updated[str(flight_id)] = row
        self._save(updated)

    def _save(self, updated: dict[str, QuotaRow]) -> None:
        if updated == self._rows:
            return
        try:
            data = {"schema_version": QUOTA_SCHEMA_VERSION, "flights": updated}
            _validated_rows(data)
            raw = json.dumps(data, separators=(",", ":")).encode()
            if len(raw) > _MAX_BYTES:
                raise ValueError("Oversized quota store.")
            fd, temporary = tempfile.mkstemp(prefix=".maps-quota-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        except (OSError, ValueError) as error:
            self.available = False
            raise QuotaError(
                f"Cannot save {self.path} ({error}). Check quota file and directory access."
            ) from error
        self._rows = updated
