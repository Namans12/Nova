from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.tool import ToolResult

from ..approvals import ApprovalManager
from ..audit import AuditLog
from ..config import TOOL_CALL_LIMIT_SEC
from ..policy import (
    DO_STEPS,
    OWNER_ONLY_TOOLS,
    WINDOWS_MCP_PREFIX,
    Decision,
    PolicyEngine,
    PolicyResult,
    Tier,
    is_read_only,
    narrowed_arguments,
    started_label,
)
from ..run_control import Run, RunControl, asking_itself, calling_run, within_run
from ..screen_check import Check, Finding, ScreenCheck
from ..steps import describe

# Belt-and-suspenders on top of the policy table (policy.py): set_config_value
# can rewrite Desktop Commander's OWN blocked-commands/allowed-directories
# lists at runtime, which is a real, documented policy-engine bypass (task
# #13 research finding). It is hard-denied here unconditionally, independent
# of whatever the tier table says, so a future table edit mistake can't
# silently reopen it. Uses the gate's own re-exposed (server-prefixed) name --
# see policy.py's GATE_UPSTREAM_TOOLS comment for why that's what
# context.message.name actually is once a second upstream is mounted.
_ALWAYS_DENY = frozenset({
    "desktop-commander_set_config_value",
    "desktop-commander_move_file",
    "windows-mcp_Move",
})

_MAX_DETAIL_ARG_CHARS = 200


def _summarize_arguments(arguments: dict | None) -> str:
    if not arguments:
        return ""
    try:
        rendered = json.dumps(arguments, default=str)
    except (TypeError, ValueError):
        rendered = str(arguments)
    return rendered if len(rendered) <= _MAX_DETAIL_ARG_CHARS else rendered[:_MAX_DETAIL_ARG_CHARS] + "..."


def _deny_result(message: str) -> ToolResult:
    return ToolResult(content=[mt.TextContent(type="text", text=message)], is_error=True)


def _note_step(run: Run, tool: str, arguments: dict | None, controls: tuple[Finding, ...], result: ToolResult) -> None:
    step = None if getattr(result, "is_error", False) else describe(tool, arguments, controls)
    if step is not None:
        run.steps.append(step)


def _cut(value, left: list[int]):
    """`value` with what goes over `left[0]` characters left out."""
    if isinstance(value, str):
        kept = value[:max(left[0], 0)]
        left[0] -= len(value)
        return kept
    if isinstance(value, list):
        return [_cut(item, left) for item in value if left[0] > 0]
    if isinstance(value, dict):
        # A small one has fixed fields, which the tool's schema may require.
        kept = {}
        for key, item in value.items():
            if left[0] > 0 or len(value) <= 50:
                left[0] -= len(key) + 4
                kept[key] = _cut(item, left)
        return kept
    left[0] -= 6  # a number, true, false or null, with its comma
    return value


def _shorten(result: ToolResult, limit: int | None, in_bytes: bool = False) -> ToolResult:
    """Cut a result its model couldn't read at all if it were longer. The model
    counts it as JSON, where quotes and line breaks take two characters."""
    def size(*forms) -> int:
        written = [json.dumps(form, ensure_ascii=False, default=str) for form in forms]
        return max(len(text.encode("utf-8", errors="replace")) if in_bytes else len(text) for text in written)

    texts = [part.text for part in result.content if isinstance(part, mt.TextContent)]
    whole, structured = size(texts, result.structured_content), result.structured_content
    if limit is None or whole <= limit:
        return result
    kept, budget = texts, limit
    for _ in range(8):  # escapes aren't spread evenly, so one try may not be enough
        kept, structured = _cut(texts, [budget]), _cut(result.structured_content, [budget])
        now = size(kept, structured)
        if now <= limit:
            break
        budget = int(budget * limit / now * 0.95)
    note = (
        "[NOVA left out the rest, because this is too long. What you are looking for may be there: scroll, close other "
        "windows or ask for a smaller part.]"
    )
    others = [part for part in result.content if not isinstance(part, mt.TextContent)]
    content = [*(mt.TextContent(type="text", text=text) for text in [*kept, note]), *others]
    if isinstance(structured, dict) and isinstance(structured.get("result"), str):
        structured["result"] += f"\n{note}"
    return ToolResult(content=content, structured_content=structured, meta=result.meta, is_error=result.is_error)


def _for_model(result: ToolResult, run: Run) -> ToolResult:
    """NOVA itself, looking for a control, needs the whole result."""
    return result if within_run.get() is not None else _shorten(result, run.result_limit, run.limit_in_bytes)


class _CommandEnded(Exception):
    """The command a call belonged to ended or was stopped before the call
    could run."""


class _ScreenChanged(Exception):
    """What is under a click is not what was checked or approved."""


# Looks again just before a checked click runs; set only when SCREEN_CHECK=on.
_last_look: ContextVar[Callable[[], Awaitable[bool]] | None] = ContextVar("nova_gate_last_look", default=None)

class _Place:
    """A call's place in line while the screen is being looked at. Looking
    takes a moment, and a key press sent just after a click must not overtake
    it. Held only until the call joins its upstream's own line, or stops to
    wait for a tap."""

    def __init__(self, line: asyncio.Lock) -> None:
        self._line = line
        self._held = False

    async def take(self) -> None:
        await self._line.acquire()
        self._held = True

    def give_up(self) -> None:
        if self._held:
            self._held = False
            self._line.release()


_place: ContextVar[_Place | None] = ContextVar("nova_gate_place", default=None)


class UpstreamSessionSerializer(Middleware):
    """Serialize concurrent calls to the same upstream MCP server, and make
    the last check before a call really runs.

    fastmcp deliberately gives each upstream in a multi-server MCPConfig ONE
    shared, already-connected session so stateful servers (Desktop
    Commander's shells, for instance) keep their state across calls -- see
    fastmcp/client/transports/config.py's _create_proxy, which connects the
    client *before* create_proxy() specifically so the factory reuses it. It
    warns about the cost on every request: "reusing existing session for all
    requests. This may cause context mixing in concurrent scenarios."

    Commands themselves run one at a time (runner.py), but one model run can
    still send several calls at once. This holds one
    lock per upstream so two requests can never interleave on a single shared
    session, while calls to *different* upstreams still run concurrently.

    Registered AFTER PolicyGateMiddleware, which makes it the inner
    middleware (FastMCP builds its chain with `reversed(self.middleware)`, so
    first-registered is outermost). That ordering is load-bearing: the
    approval wait happens in the outer policy middleware, so a call parked
    for two minutes waiting on a phone tap does NOT hold this lock and
    block every other tool call in the meantime.

    Being innermost also makes this the right place to ask whether the command
    is still running: every wait (approval, this lock) is already over.
    """

    def __init__(self, control: RunControl) -> None:
        self._control = control
        self._locks: dict[str, asyncio.Lock] = {}

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        # Tool names arrive server-prefixed once two or more upstreams are
        # mounted ("desktop-commander_read_file") -- see policy.py's
        # GATE_UPSTREAM_TOOLS comment. The prefix is exactly the dict key
        # from _build_upstream_servers, and those keys use "-", never "_",
        # so splitting on the first "_" recovers the upstream name.
        if context.message.name == DO_STEPS:
            return await call_next(context)  # each of its steps comes through here as a call of its own
        upstream = context.message.name.split("_", 1)[0]
        lock = self._locks.setdefault(upstream, asyncio.Lock())
        if lock.locked():
            logging.info(
                "Gate: %r is already handling a call; serializing this one to protect its shared session",
                upstream,
            )
        try:
            # Covers waiting for the lock too, so the total stays bounded.
            async with asyncio.timeout(TOOL_CALL_LIMIT_SEC):
                place = _place.get()
                if place is not None:
                    # The next call wakes only after this one is waiting for `lock`.
                    place.give_up()
                async with lock:
                    run = calling_run.get()
                    if not self._control.allows(run):
                        raise _CommandEnded
                    last_look = _last_look.get()
                    if last_look is not None:
                        if not await last_look():
                            raise _ScreenChanged
                        if not self._control.allows(run):  # looking took a moment
                            raise _CommandEnded
                    run.note_started(started_label(context.message.name, context.message.arguments))
                    return await call_next(context)
        except TimeoutError:
            logging.warning("Gate: %s took longer than %.0f s", context.message.name, TOOL_CALL_LIMIT_SEC)
            return _deny_result(
                f"{context.message.name} did not finish within {TOOL_CALL_LIMIT_SEC:.0f} seconds. It may still be running."
            )


class PolicyGateMiddleware(Middleware):
    """Every tool call proxied through NOVA's gate passes through here
    before it ever reaches the real upstream MCP server. Uses the exact same
    PolicyEngine/AuditLog/ApprovalManager instances dispatcher.py uses for
    local actions -- one gate, one audit trail, regardless of whether the
    action came from a fast-path regex or a real MCP tool call. See spec.md
    section 5c/6/7 and dispatcher.py's `_gate()` for the sibling
    implementation this deliberately mirrors."""

    def __init__(
        self, policy: PolicyEngine, audit: AuditLog, approvals: ApprovalManager, control: RunControl,
        *, dry_run: bool = False, screen: ScreenCheck | None = None,
    ) -> None:
        self._policy = policy
        self._audit = audit
        self._approvals = approvals
        self._control = control
        self._dry_run = dry_run
        self._screen = screen
        self._clicks_line = asyncio.Lock()

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        outer = within_run.get()
        run = outer if outer is not None else self._control.current
        calling_run.set(run)
        _last_look.set(None)
        _place.set(None)
        if run is None:
            return await self._in_turn(context, call_next, run)
        run.calls += 1
        try:
            return await self._in_turn(context, call_next, run)
        finally:
            run.calls -= 1

    async def _in_turn(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        run: Run | None,
    ) -> ToolResult:
        looks = self._screen is not None and self._screen.mode != "off"
        if not looks or not context.message.name.startswith(WINDOWS_MCP_PREFIX):
            return await self._handle(context, call_next, run)
        place = _Place(self._clicks_line)
        await place.take()
        _place.set(place)
        try:
            return await self._handle(context, call_next, run)
        finally:
            place.give_up()

    async def _look(self, tool_name: str, arguments: dict | None) -> Check | None:
        if self._screen is None:
            return None
        try:
            return await self._screen.check(tool_name, arguments)
        except Exception:
            if self._screen.mode != "log":
                raise  # no check, no click
            logging.exception("The screen check failed; carrying on because it is only logging")
            return None

    async def _handle(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        run: Run | None,
    ) -> ToolResult:
        tool_name = context.message.name
        arguments = context.message.arguments
        detail = f"{tool_name}({_summarize_arguments(arguments)})"
        command_id = run.id if run is not None else None

        if not self._control.allows(run):
            logging.warning("Gate: refused %s because no command is running", tool_name)
            row_id = await self._audit.record(
                utterance=detail, action=tool_name, tier=2, decision="deny",
                reason=self._control.closed_reason or "no command is running", command_id=command_id,
            )
            await self._audit.resolve(row_id, "denied")
            return _deny_result("The command this belongs to has ended. Stop here.")

        if tool_name in _ALWAYS_DENY:
            logging.warning("Gate: hard-denied %s regardless of policy table", tool_name)
            row_id = await self._audit.record(
                utterance=detail, action=tool_name, tier=2, decision="deny", reason="hard-denied unconditionally",
                command_id=command_id,
            )
            await self._audit.resolve(row_id, "denied")
            return _deny_result(f"{tool_name} is never allowed, regardless of approval.")

        if tool_name in OWNER_ONLY_TOOLS and not asking_itself.get():
            logging.warning("Gate: refused %s, which only NOVA itself may call", tool_name)
            row_id = await self._audit.record(
                utterance=detail, action=tool_name, tier=2, decision="deny", reason="only for what the owner says",
                command_id=command_id,
            )
            await self._audit.resolve(row_id, "denied")
            return _deny_result("Only the owner can change NOVA's notes, by saying so: 'remember that ...'.")

        # Arguments, not just the name: a tool's tier can depend on which
        # mode it was called in (FileSystem read vs delete, Type with or
        # without press_enter). See policy.py's _ARG_RULES for why, and for
        # the fail-closed guarantee when arguments are missing or malformed.
        result = self._policy.evaluate(tool_name, arguments=arguments)
        check = await self._look(tool_name, arguments) if result.decision is not Decision.DENY else None
        controls = check.findings if check is not None else ()
        if check is not None and self._screen.mode == "log":
            note = check.note(already_asks=result.decision is Decision.ASK)
            result = PolicyResult(result.decision, result.tier, f"{result.reason}; {note}")
            check = None  # recorded, and otherwise as if it had not looked
        elif check is not None:
            if check.refusal:
                result = PolicyResult(Decision.DENY, result.tier, f"screen check: {check.refusal}")
            else:
                detail = check.question
                if check.risk and result.decision is Decision.ALLOW:
                    result = PolicyResult(Decision.ASK, Tier.ASK, f"screen check: {check.risk}")
        row_id = await self._audit.record(
            utterance=detail, action=tool_name, tier=result.tier.value,
            decision=result.decision.value, reason=result.reason, command_id=command_id,
        )

        if check is not None and check.refusal:
            await self._audit.resolve(row_id, "denied")
            return _deny_result(check.refusal)

        if self._dry_run and result.decision is not Decision.DENY and not is_read_only(tool_name, arguments):
            await self._audit.resolve(row_id, "dry_run")
            asked = "asked for approval:" if result.decision is Decision.ASK else "run"
            # Marked as an error only because tools with an output schema may
            # not succeed without matching data, and there is none to give.
            return _deny_result(
                f"Dry run: would have {asked} {detail.rstrip('?')}. Nothing was changed. This is expected: "
                "say what you would have done, and carry on."
            )

        if check is not None:
            approved = result.decision is Decision.ASK
            _last_look.set(lambda: self._screen.still_ok(check, tool_name, arguments, approved=approved))

        context = context.copy(message=context.message.model_copy(
            update={"arguments": narrowed_arguments(tool_name, arguments)},
        ))

        if result.decision is not Decision.DENY and not is_read_only(tool_name, arguments):
            run.changes += 1

        if result.decision is Decision.ALLOW:
            try:
                tool_result = await call_next(context)
            except _CommandEnded:
                await self._audit.resolve(row_id, "not_run")
                return _deny_result("The command this belongs to has ended. Stop here.")
            except _ScreenChanged:
                return await self._screen_changed(row_id)
            except Exception:
                await self._audit.resolve(row_id, "failed")
                raise
            await self._audit.resolve(row_id, "failed" if getattr(tool_result, "is_error", False) else "completed")
            _note_step(run, tool_name, arguments, controls, tool_result)
            return _for_model(tool_result, run)

        if result.decision is Decision.DENY:
            await self._audit.resolve(row_id, "denied")
            return _deny_result(f"{tool_name} is not allowed from voice ({result.reason}).")

        # Decision.ASK
        if not self._approvals.configured:
            await self._audit.resolve(row_id, "denied_no_approval_transport")
            return _deny_result(f"{tool_name} needs approval, but approvals aren't set up yet.")

        # The command may have ended while the lines above waited on the audit
        # log, and its approvals were already denied then. Don't ask for one now.
        if not self._control.allows(run):
            await self._audit.resolve(row_id, "not_run")
            return _deny_result("The command this belongs to has ended. Stop here.")
        place = _place.get()
        if place is not None:
            place.give_up()  # nothing else should wait for a tap on the phone
        outcome = await self._approvals.request(detail)
        await self._audit.resolve(row_id, "approved" if outcome.approved else f"not_approved:{outcome.reason}")
        if not outcome.approved:
            return _deny_result(f"Approval for {tool_name} was denied or timed out.")
        try:
            tool_result = await call_next(context)
            _note_step(run, tool_name, arguments, controls, tool_result)
            return _for_model(tool_result, run)
        except _CommandEnded:
            await self._audit.resolve(row_id, "approved_but_not_run")
            return _deny_result("The command this belongs to has ended. Stop here.")
        except _ScreenChanged:
            return await self._screen_changed(row_id)

    async def _screen_changed(self, row_id: int) -> ToolResult:
        await self._audit.resolve(row_id, "screen_changed")
        return _deny_result("Not done: the screen changed in the meantime. Look at the screen again, then decide.")
