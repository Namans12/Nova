from __future__ import annotations

import asyncio
import json
import logging

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.tool import ToolResult

from ..approvals import ApprovalManager
from ..audit import AuditLog
from ..policy import Decision, PolicyEngine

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


class UpstreamSessionSerializer(Middleware):
    """Serialize concurrent calls to the same upstream MCP server.

    fastmcp deliberately gives each upstream in a multi-server MCPConfig ONE
    shared, already-connected session so stateful servers (Desktop
    Commander's shells, for instance) keep their state across calls -- see
    fastmcp/client/transports/config.py's _create_proxy, which connects the
    client *before* create_proxy() specifically so the factory reuses it. It
    warns about the cost on every request: "reusing existing session for all
    requests. This may cause context mixing in concurrent scenarios."

    Concurrent scenarios are real here: a local wake-word dispatch and an
    Alexa command arriving over the relay both reach this gate, and the
    owner's own log caught two Codex sessions running at once. This holds one
    lock per upstream so two requests can never interleave on a single shared
    session, while calls to *different* upstreams still run concurrently.

    Registered AFTER PolicyGateMiddleware, which makes it the inner
    middleware (FastMCP builds its chain with `reversed(self.middleware)`, so
    first-registered is outermost). That ordering is load-bearing: the
    approval wait happens in the outer policy middleware, so a call parked
    for two minutes waiting on a phone tap does NOT hold this lock and
    block every other tool call in the meantime.
    """

    def __init__(self) -> None:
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
        upstream = context.message.name.split("_", 1)[0]
        lock = self._locks.setdefault(upstream, asyncio.Lock())
        if lock.locked():
            logging.info(
                "Gate: %r is already handling a call; serializing this one to protect its shared session",
                upstream,
            )
        async with lock:
            return await call_next(context)


class PolicyGateMiddleware(Middleware):
    """Every tool call proxied through NOVA's gate passes through here
    before it ever reaches the real upstream MCP server. Uses the exact same
    PolicyEngine/AuditLog/ApprovalManager instances dispatcher.py uses for
    local actions -- one gate, one audit trail, regardless of whether the
    action came from a fast-path regex or a real MCP tool call. See spec.md
    section 5c/6/7 and dispatcher.py's `_gate()` for the sibling
    implementation this deliberately mirrors."""

    def __init__(self, policy: PolicyEngine, audit: AuditLog, approvals: ApprovalManager) -> None:
        self._policy = policy
        self._audit = audit
        self._approvals = approvals

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = context.message.name
        arguments = context.message.arguments
        detail = f"{tool_name}({_summarize_arguments(arguments)})"

        if tool_name in _ALWAYS_DENY:
            logging.warning("Gate: hard-denied %s regardless of policy table", tool_name)
            row_id = await self._audit.record(
                utterance=detail, action=tool_name, tier=2, decision="deny", reason="hard-denied unconditionally",
            )
            await self._audit.resolve(row_id, "denied")
            return _deny_result(f"{tool_name} is never allowed, regardless of approval.")

        # Arguments, not just the name: a tool's tier can depend on which
        # mode it was called in (FileSystem read vs delete, Type with or
        # without press_enter). See policy.py's _ARG_RULES for why, and for
        # the fail-closed guarantee when arguments are missing or malformed.
        result = self._policy.evaluate(tool_name, arguments=arguments)
        row_id = await self._audit.record(
            utterance=detail, action=tool_name, tier=result.tier.value,
            decision=result.decision.value, reason=result.reason,
        )

        if result.decision is Decision.ALLOW:
            try:
                tool_result = await call_next(context)
            except Exception:
                await self._audit.resolve(row_id, "failed")
                raise
            await self._audit.resolve(row_id, "failed" if getattr(tool_result, "is_error", False) else "completed")
            return tool_result

        if result.decision is Decision.DENY:
            await self._audit.resolve(row_id, "denied")
            return _deny_result(f"{tool_name} is not allowed from voice ({result.reason}).")

        # Decision.ASK
        if not self._approvals.configured:
            await self._audit.resolve(row_id, "denied_no_approval_transport")
            return _deny_result(f"{tool_name} needs approval, but approvals aren't set up yet.")

        outcome = await self._approvals.request(detail)
        await self._audit.resolve(row_id, "approved" if outcome.approved else f"not_approved:{outcome.reason}")
        if not outcome.approved:
            return _deny_result(f"Approval for {tool_name} was denied or timed out.")
        return await call_next(context)
