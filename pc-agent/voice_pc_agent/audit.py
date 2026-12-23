from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    utterance TEXT,
    action TEXT NOT NULL,
    tier INTEGER NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    outcome TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    command_id TEXT
)
"""


@dataclass(frozen=True)
class AuditRow:
    id: int
    utterance: str
    action: str
    tier: int
    decision: str
    reason: str
    outcome: str | None
    created_at: str
    resolved_at: str | None
    command_id: str | None = None  # run_control.Run.id; ties a tool call to the command that caused it


class AuditLog:
    """One line per policy decision: what was asked, what tier it was, what
    was decided, and how it was eventually resolved. sqlite3 is used
    synchronously and every call is pushed to a thread, since it's a small
    local file and this is a low-frequency, latency-insensitive path (a
    voice command's audit write should never be the thing that makes the
    command feel slow)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            with connection:
                connection.execute(_SCHEMA)
                columns = {row[1] for row in connection.execute("PRAGMA table_info(audit_log)")}
                if "command_id" not in columns:  # a log from before this column existed
                    connection.execute("ALTER TABLE audit_log ADD COLUMN command_id TEXT")
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path)

    async def record(
        self, *, utterance: str, action: str, tier: int, decision: str, reason: str, command_id: str | None = None,
    ) -> int:
        return await asyncio.to_thread(self._record_sync, utterance, action, tier, decision, reason, command_id)

    def _record_sync(
        self, utterance: str, action: str, tier: int, decision: str, reason: str, command_id: str | None,
    ) -> int:
        # sqlite3.Connection's own context manager only commits/rolls back
        # the transaction on exit -- it does NOT close the connection. Not
        # closing it leaks a file handle per call, which is invisible on
        # Linux/macOS but locks the file on Windows (this is where the
        # smoke test caught it: a temp-dir cleanup failed with
        # "process cannot access the file" after only a handful of calls).
        # Every method here closes explicitly in a finally, for that reason.
        now = datetime.now(UTC).isoformat()
        connection = self._connect()
        try:
            with connection:
                cursor = connection.execute(
                    "INSERT INTO audit_log (utterance, action, tier, decision, reason, created_at, command_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (utterance, action, tier, decision, reason, now, command_id),
                )
                return int(cursor.lastrowid)
        finally:
            connection.close()

    async def resolve(self, row_id: int, outcome: str) -> None:
        await asyncio.to_thread(self._resolve_sync, row_id, outcome)

    def _resolve_sync(self, row_id: int, outcome: str) -> None:
        now = datetime.now(UTC).isoformat()
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    "UPDATE audit_log SET outcome = ?, resolved_at = ? WHERE id = ?",
                    (outcome, now, row_id),
                )
        finally:
            connection.close()

    async def recent(self, limit: int = 20) -> list[AuditRow]:
        return await asyncio.to_thread(self._recent_sync, limit)

    def _recent_sync(self, limit: int) -> list[AuditRow]:
        connection = self._connect()
        try:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT id, utterance, action, tier, decision, reason, outcome, created_at, resolved_at, command_id "
                "FROM audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            connection.close()
        return [AuditRow(**dict(row)) for row in rows]
