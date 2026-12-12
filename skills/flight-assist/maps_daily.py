"""Shared Pacific-day Distance Matrix admission and attempted-element counts."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")


class MapsDaily:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        try:
            with connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 1:
                    yield connection
                    return
                if version != 0:
                    raise sqlite3.DatabaseError(f"Unsupported Maps daily state version {version}")
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS elements (
                        day TEXT, caller TEXT, count INTEGER NOT NULL,
                        schema_version INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (day, caller)
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS holds (
                        day TEXT PRIMARY KEY, schema_version INTEGER NOT NULL DEFAULT 1
                    )
                """)
                connection.execute("PRAGMA user_version = 1")
                yield connection
        finally:
            connection.close()

    def admit(self, day: str, caller: str, elements: int) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO elements (day, caller, count)
                SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM holds WHERE day = ?)
                ON CONFLICT (day, caller) DO UPDATE SET count = count + excluded.count
                """,
                (day, caller, elements, day),
            )
            return cursor.rowcount == 1

    def hold(self, day: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute("INSERT OR IGNORE INTO holds (day) VALUES (?)", (day,))
            return cursor.rowcount == 1

    def counts(self, day: str) -> dict[str, int]:
        with self._connect() as connection:
            return dict(
                connection.execute("SELECT caller, count FROM elements WHERE day = ?", (day,))
            )


def pacific_day() -> str:
    return datetime.now(PACIFIC).date().isoformat()
