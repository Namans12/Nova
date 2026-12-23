"""NOVA's own trigger engine: timed (schedule) and event (webhook) triggers
that reach the exact same Dispatcher.handle() every voice command already
goes through -- same policy tiers, same audit log, same approval path.

Deliberately NOT a port of codex-triggers (the Node/TS project researched
for this): that engine's core job is running arbitrary, sandboxed,
creator-written code in a `node:worker_threads` Worker. NOVA doesn't need
that -- a "trigger" here is just "call dispatcher.handle(message) on a
schedule, or when a webhook arrives with the right token." That's a small
enough job to do natively in Python, in-process, with no new language
runtime, no new subprocess to supervise, and no Node 24/pnpm install.

Two trigger kinds:
  - "schedule": a cron expression (croniter), polled by TriggerScheduler.
  - "webhook":  a per-trigger random token. Firing happens from
    __main__.py's RelayMessages, reached via the Worker's own /trigger
    route over the SAME authenticated WebSocket relay used for commands and
    approvals (worker/src/index.ts) -- already public, already reachable
    from a phone, with no new tunnel/VPN/port-forward needed.

Storage is a small SQLite file, same pattern as audit.py: a plain
threading.Lock plus asyncio.to_thread for the actual blocking sqlite3 calls.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from croniter import croniter

from .notify import send_away_alert


@dataclass(frozen=True)
class Trigger:
    id: int
    name: str
    kind: str  # "schedule" or "webhook"
    enabled: bool
    cron_expr: str | None
    message: str
    token: str | None
    last_fired_at: str | None
    next_run_at: str | None


class TriggerError(ValueError):
    """A trigger definition was invalid (bad cron expression, duplicate
    name, unknown name) -- the caller's fault, not an internal error."""


class TriggerStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS triggers (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT UNIQUE NOT NULL,
                        kind TEXT NOT NULL CHECK(kind IN ('schedule', 'webhook')),
                        enabled INTEGER NOT NULL DEFAULT 1,
                        cron_expr TEXT,
                        message TEXT NOT NULL,
                        token TEXT,
                        last_fired_at TEXT,
                        next_run_at TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _row_to_trigger(row: sqlite3.Row) -> Trigger:
        return Trigger(
            id=row["id"], name=row["name"], kind=row["kind"], enabled=bool(row["enabled"]),
            cron_expr=row["cron_expr"], message=row["message"], token=row["token"],
            last_fired_at=row["last_fired_at"], next_run_at=row["next_run_at"],
        )

    # ---------- sync implementations (run off the event loop via to_thread) ----------

    def _create_schedule_sync(self, name: str, cron_expr: str, message: str) -> Trigger:
        # croniter raises its own ValueError on a malformed expression --
        # deliberately not caught here, so a bad cron string fails loudly
        # with croniter's own message rather than silently storing a
        # trigger that will never actually fire.
        now = datetime.now(timezone.utc)
        next_run_at = croniter(cron_expr, now).get_next(datetime)
        with self._lock:
            conn = self._connect()
            try:
                try:
                    conn.execute(
                        "INSERT INTO triggers (name, kind, cron_expr, message, next_run_at, created_at) "
                        "VALUES (?, 'schedule', ?, ?, ?, ?)",
                        (name, cron_expr, message, next_run_at.isoformat(), now.isoformat()),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise TriggerError(f"A trigger named {name!r} already exists") from exc
                row = conn.execute("SELECT * FROM triggers WHERE name = ?", (name,)).fetchone()
            finally:
                conn.close()
        return self._row_to_trigger(row)

    def _create_webhook_sync(self, name: str, message: str) -> Trigger:
        token = secrets.token_urlsafe(24)
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                try:
                    conn.execute(
                        "INSERT INTO triggers (name, kind, message, token, created_at) "
                        "VALUES (?, 'webhook', ?, ?, ?)",
                        (name, message, token, now),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise TriggerError(f"A trigger named {name!r} already exists") from exc
                row = conn.execute("SELECT * FROM triggers WHERE name = ?", (name,)).fetchone()
            finally:
                conn.close()
        return self._row_to_trigger(row)

    def _list_sync(self) -> list[Trigger]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM triggers ORDER BY id").fetchall()
            finally:
                conn.close()
        return [self._row_to_trigger(r) for r in rows]

    def _get_by_name_sync(self, name: str) -> Trigger | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM triggers WHERE name = ?", (name,)).fetchone()
            finally:
                conn.close()
        return self._row_to_trigger(row) if row else None

    def _delete_sync(self, name: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute("DELETE FROM triggers WHERE name = ?", (name,))
                conn.commit()
            finally:
                conn.close()
        return cursor.rowcount > 0

    def _set_enabled_sync(self, name: str, enabled: bool) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    "UPDATE triggers SET enabled = ? WHERE name = ?", (1 if enabled else 0, name),
                )
                conn.commit()
            finally:
                conn.close()
        return cursor.rowcount > 0

    def _run_now_sync(self, name: str) -> bool:
        """Force a schedule trigger to fire on TriggerScheduler's next poll,
        rather than firing it synchronously here -- this method runs inside
        a gate tool subprocess (triggers_server.py), a different OS process
        from the one running the scheduler/dispatcher, so it has no way to
        call dispatcher.handle() directly. Setting next_run_at to "now"
        (bounded by the scheduler's own poll interval, not instant) is the
        cross-process handoff.

        Requires enabled = 1 in the same WHERE clause the scheduler itself
        polls with (due_schedule_triggers) -- without this, a disabled
        trigger would report success here but the scheduler would still
        silently skip it, a real (caught in testing) mismatch between what
        this reports and what actually happens."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    "UPDATE triggers SET next_run_at = ? WHERE name = ? AND kind = 'schedule' AND enabled = 1",
                    (now, name),
                )
                conn.commit()
            finally:
                conn.close()
        return cursor.rowcount > 0

    def _due_schedule_triggers_sync(self, now: datetime) -> list[Trigger]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM triggers WHERE kind = 'schedule' AND enabled = 1 AND next_run_at <= ?",
                    (now.isoformat(),),
                ).fetchall()
            finally:
                conn.close()
        return [self._row_to_trigger(r) for r in rows]

    def _mark_fired_sync(self, trigger_id: int, fired_at: datetime, cron_expr: str | None) -> None:
        next_run_at = croniter(cron_expr, fired_at).get_next(datetime).isoformat() if cron_expr else None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE triggers SET last_fired_at = ?, next_run_at = ? WHERE id = ?",
                    (fired_at.isoformat(), next_run_at, trigger_id),
                )
                conn.commit()
            finally:
                conn.close()

    # ---------- async public API ----------

    async def create_schedule(self, name: str, cron_expr: str, message: str) -> Trigger:
        return await asyncio.to_thread(self._create_schedule_sync, name, cron_expr, message)

    async def create_webhook(self, name: str, message: str) -> Trigger:
        return await asyncio.to_thread(self._create_webhook_sync, name, message)

    async def list_triggers(self) -> list[Trigger]:
        return await asyncio.to_thread(self._list_sync)

    async def get_by_name(self, name: str) -> Trigger | None:
        return await asyncio.to_thread(self._get_by_name_sync, name)

    async def delete(self, name: str) -> bool:
        return await asyncio.to_thread(self._delete_sync, name)

    async def set_enabled(self, name: str, enabled: bool) -> bool:
        return await asyncio.to_thread(self._set_enabled_sync, name, enabled)

    async def run_now(self, name: str) -> bool:
        return await asyncio.to_thread(self._run_now_sync, name)

    async def due_schedule_triggers(self, now: datetime) -> list[Trigger]:
        return await asyncio.to_thread(self._due_schedule_triggers_sync, now)

    async def mark_fired(self, trigger_id: int, fired_at: datetime, cron_expr: str | None) -> None:
        await asyncio.to_thread(self._mark_fired_sync, trigger_id, fired_at, cron_expr)

    async def verify_webhook(self, name: str, token: str) -> Trigger | None:
        """Returns the trigger only if it exists, is a webhook trigger, is
        enabled, and the token matches -- constant-structure check via
        secrets.compare_digest so a mismatched token can't be timed to
        narrow down the real one character by character."""
        trigger = await self.get_by_name(name)
        if trigger is None or trigger.kind != "webhook" or not trigger.enabled or trigger.token is None:
            return None
        if not secrets.compare_digest(trigger.token, token):
            return None
        return trigger


async def fire_trigger(dispatcher, speaker, trigger: Trigger, *, approvals=None, echo_device_name=None) -> bool:
    """Dispatch a fired trigger's message through the exact same path a
    voice command takes -- same policy tiers, same audit log, same approval
    wait if the message needs one. Always sends an away-alert, unlike the
    wake-word pipeline's 15s threshold: a trigger-fired dispatch is
    unattended BY DEFINITION -- the owner is never watching a schedule or
    webhook fire, so there is no "might have walked away" to test for.

    The answer is spoken ONCE, on `speaker` (the PC-side voice). The alert
    is a short heads-up naming the trigger, and deliberately does NOT carry
    the answer text -- this used to pass `result.spoken` into the Echo as
    well, so every single firing said the same sentence twice on two
    different devices.

    A trigger's message can turn out to need Tier-1 approval (the trigger
    itself is created at Tier 0 -- see triggers_server.py's docstring for
    why creation and firing are deliberately evaluated separately). If
    nobody answers the approval prompt, this behaves exactly like an
    unanswered approval anywhere else in NOVA: the dispatch reports denied,
    logged, spoken -- it does not raise or crash the scheduler.

    Returns False if the owner stopped it.
    """
    try:
        result = await dispatcher.handle(trigger.message, history=None, say_now=speaker.say, from_owner=False)
        if result.category == "stopped":
            return False  # the owner stopped it and has already been told
        await speaker.say(result.spoken)
        await send_away_alert(
            dispatcher.audit,
            f"Trigger {trigger.name!r} finished.",
            approvals=approvals,
            echo_device_name=echo_device_name,
            action="trigger_fired",
        )
    except Exception:
        logging.exception("Trigger %r failed while dispatching", trigger.name)
    return True


class TriggerScheduler:
    """Polls for due schedule triggers and fires them. Runs as one
    background asyncio task in __main__.py's run(), same lifecycle as
    gate_task/wakeword_task."""

    def __init__(
        self, store: TriggerStore, dispatcher, speaker, *, poll_interval_sec: float = 30.0,
        approvals=None, echo_device_name: str | None = None,
    ) -> None:
        self._store = store
        self._dispatcher = dispatcher
        self._speaker = speaker
        self._poll_interval_sec = poll_interval_sec
        # Carried purely so fire_trigger can send its away-alert to both the
        # phone and the Echo; the scheduler itself never notifies anyone.
        self._approvals = approvals
        self._echo_device_name = echo_device_name

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self._poll_interval_sec)
            now = datetime.now(timezone.utc)
            due = await self._store.due_schedule_triggers(now)
            stopped = False
            for trigger in due:
                # Mark fired BEFORE dispatching, not after: dispatching can
                # itself take minutes (a slow Codex call, or a Tier-1
                # approval wait) -- marking first means a trigger whose
                # message is still running when the next poll tick happens
                # can't be picked up and fired a second time concurrently.
                await self._store.mark_fired(trigger.id, now, trigger.cron_expr)
                if stopped:
                    logging.info("Skipping trigger %r, due when the owner said stop", trigger.name)
                    continue
                stopped = not await fire_trigger(
                    self._dispatcher, self._speaker, trigger,
                    approvals=self._approvals, echo_device_name=self._echo_device_name,
                )
