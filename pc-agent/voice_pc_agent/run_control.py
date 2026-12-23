from __future__ import annotations

import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field

from .steps import Step


@dataclass(eq=False)
class Run:
    """One command being carried out, whichever channel it came from."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    # Apps and programs this command launched, in words fit to speak. Stop
    # does not close them, so it names them instead.
    started: list[str] = field(default_factory=list)
    # False for triggers: the model can create those, so what they say is not
    # the owner speaking.
    from_owner: bool = True
    steps: list[Step] = field(default_factory=list)  # what it has changed so far
    result_limit: int | None = None  # the longest tool result that its model can read, in characters
    limit_in_bytes: bool = False  # or in bytes

    def note_started(self, label: str | None) -> None:
        if label and label not in self.started:
            self.started.append(label)


# True while NOVA itself, not the model, is calling a memory tool. Model calls
# arrive over HTTP in tasks of their own, so they can never see it set.
asking_itself: ContextVar[bool] = ContextVar("nova_asking_itself", default=False)

# The command the current task is working on. Only reaches code running inside
# that task: gate calls arrive over HTTP in tasks of their own, so the gate
# uses RunControl.current instead.
current_run: ContextVar[Run | None] = ContextVar("nova_current_run", default=None)


class RunControl:
    """What the command runner tells the gate: which command is running, and
    whether tool calls are allowed at all.

    Only one command runs at a time (runner.py), so any gate call that arrives
    belongs to `current`. With no command running, nothing legitimate can be
    calling, so the gate refuses."""

    def __init__(self) -> None:
        self.current: Run | None = None
        self.closed_reason: str | None = None

    def begin(self) -> Run:
        self.current = Run()
        return self.current

    def end(self, run: Run) -> None:
        if self.current is run:
            self.current = None

    def allows(self, run: Run | None) -> bool:
        return run is not None and run is self.current and self.closed_reason is None

    def close(self, reason: str) -> None:
        self.closed_reason = reason

    def open(self) -> None:
        self.closed_reason = None
