from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable

from .approvals import ApprovalManager
from .dispatcher import DispatchResult, Dispatcher
from .run_control import Run, RunControl, current_run

RESTART_NEEDED = "NOVA needs a restart before it can do anything else."
WAITING_FOR_APPROVAL = "I'm waiting for your approval on your phone. I'll do this next."
_STOP_LIMIT_SEC = 15.0


def is_stop_request(utterance: str) -> bool:
    """Exact phrases only: "stop the music" is a request, not Stop."""
    text = " ".join(re.sub(r"[.!?,]", " ", utterance).lower().split())
    return bool(re.fullmatch(r"(?:please )?(?:stop|cancel)(?: everything)?(?: please)?", text))


def _stopped_message(started: list[str]) -> str:
    if not started:
        return "Stopped."
    names = started[0] if len(started) == 1 else ", ".join(started[:-1]) + " and " + started[-1]
    return f"Stopped. {names[0].upper()}{names[1:]} may still be running."


class CommandRunner:
    """The one way into the dispatcher for every channel.

    Alexa, the wake word, webhooks and schedules share one mouse and keyboard,
    so commands run one at a time, first come, first served. Has the
    dispatcher's own handle(), so a channel needs to know nothing else."""

    def __init__(self, dispatcher: Dispatcher, approvals: ApprovalManager, control: RunControl) -> None:
        self._dispatcher = dispatcher
        self._approvals = approvals
        self._control = control
        self._turn = asyncio.Lock()  # wakes waiters in the order they arrived
        self._queued = 0
        self._stops = 0  # commands from before the latest Stop must not run
        self._task: asyncio.Task[DispatchResult] | None = None
        self._stopping: asyncio.Task[str] | None = None
        self._needs_restart = False
        self._shutting_down = False
        self._background: set[asyncio.Task] = set()

    @property
    def audit(self):
        return self._dispatcher.audit

    async def handle(
        self,
        utterance: str,
        history: list[dict] | None = None,
        location: dict[str, str] | None = None,
        *,
        say_now: Callable[[str], Awaitable[float]] | None = None,
        from_owner: bool = True,
    ) -> DispatchResult:
        """`say_now` speaks on the caller's own device while it waits.
        `from_owner` is False for triggers, which may not change notes."""
        if is_stop_request(utterance):
            return DispatchResult(await self.stop(), "stopped")
        if self._dispatcher.skips_queue(utterance):
            token = current_run.set(Run(from_owner=from_owner))  # only gives its audit rows an id; the gate never sees it
            try:
                return await self._dispatcher.handle(utterance, history=history, location=location)
            finally:
                current_run.reset(token)
        if self._shutting_down:
            return DispatchResult("", "stopped")
        if self._needs_restart:
            return DispatchResult(RESTART_NEEDED, "needs_restart")

        stops = self._stops
        if self._approvals.waiting and say_now is not None:
            self._in_background(say_now(WAITING_FOR_APPROVAL))
        # No await above this line: it would let a later command go first.
        self._queued += 1
        try:
            await self._turn.acquire()
        finally:
            self._queued -= 1
        try:
            if stops != self._stops or self._shutting_down:
                return DispatchResult("", "stopped")
            if self._needs_restart:
                return DispatchResult(RESTART_NEEDED, "needs_restart")
            run = self._control.begin()
            run.from_owner = from_owner
            self._task = asyncio.create_task(self._carry_out(run, utterance, history, location))
            try:
                return await self._task
            except asyncio.CancelledError:
                if stops == self._stops:
                    raise  # NOVA is shutting down, not being told to stop
                return DispatchResult("", "stopped")
            finally:
                self._control.end(run)
                self._approvals.deny_all("command ended")
                if self._dispatcher.process_stuck:
                    self._lock_down()
        finally:
            self._turn.release()

    async def _carry_out(self, run: Run, utterance: str, history, location) -> DispatchResult:
        current_run.set(run)
        return await self._dispatcher.handle(utterance, history=history, location=location)

    def shut_down(self) -> None:
        """Start nothing more. Otherwise cancelling the running command on the
        way out would let the next one in line begin."""
        self._shutting_down = True

    async def stop(self) -> str:
        """End the current command and drop the waiting ones. Returns what to
        say about it."""
        if self._stopping is None or self._stopping.done():
            self._stopping = asyncio.create_task(self._stop())
        return await asyncio.shield(self._stopping)

    async def _stop(self) -> str:
        task, run, queued = self._task, self._control.current, self._queued
        self._stops += 1
        if task is None or task.done():
            if self._needs_restart:
                return RESTART_NEEDED
            return "Stopped." if queued else "Nothing is running."
        logging.info("Stopping command %s", run.id if run else "(unknown)")
        self._control.close("stopping")
        self._approvals.deny_all("stopped")
        # Ending the model's processes is part of the command's own clean-up
        # (Dispatcher._ask_model), so waiting for the task waits for that too.
        task.cancel()
        await asyncio.wait({task}, timeout=_STOP_LIMIT_SEC)
        if not task.done() or self._dispatcher.process_stuck:
            self._lock_down()
            return f"I couldn't confirm that everything stopped. {RESTART_NEEDED}"
        self._control.open()
        return _stopped_message(run.started if run else [])

    def _lock_down(self) -> None:
        logging.error("A stopped command may still be running; refusing all tool calls until NOVA restarts")
        self._needs_restart = True
        self._control.close("a stopped command may still be running")

    def _in_background(self, awaitable: Awaitable) -> None:
        async def quietly() -> None:
            try:
                await awaitable
            except Exception:
                logging.warning("Could not say that a command is waiting", exc_info=True)

        task = asyncio.create_task(quietly())
        self._background.add(task)
        task.add_done_callback(self._background.discard)
