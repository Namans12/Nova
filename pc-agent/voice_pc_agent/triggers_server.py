"""NOVA's trigger-management MCP server: lets Codex (and therefore any
voice command) create, list, enable/disable, and delete schedule/webhook
triggers -- "every morning at 7, give me a brief" or "let me know on the
front-door webhook" become things NOVA can set up for itself, not just a
config file the owner edits by hand.

Runs as its own gate upstream subprocess (separate OS process from
__main__.py's own TriggerScheduler/webhook handling), so it shares nothing
in-process with the running dispatcher -- it only ever touches trigger
DEFINITIONS via the same TRIGGERS_DB_PATH sqlite file. It cannot fire a
trigger directly for that reason: run_trigger_now() below sets a schedule
trigger's next_run_at to "now" and lets __main__.py's own TriggerScheduler
(running in the main process, the only one holding the real Dispatcher) pick
it up on its next poll -- see triggers.py's TriggerStore._run_now_sync.

Deliberately Tier 0 for every tool here (see policy.py): creating a trigger
is inert metadata until it fires. The real risk decision happens when it
DOES fire -- fire_trigger() (triggers.py) routes the trigger's own message
through the identical Dispatcher.handle() every voice command uses, so a
trigger whose message needs Tier-1 approval pauses for that approval each
time it fires, exactly like a voice command would. See SECURITY.md for what
that means for an unattended trigger and an unanswered approval.

Run: python -m voice_pc_agent.triggers_server (stdio transport, spawned by
gate/server.py exactly like every other upstream).
"""
from __future__ import annotations

import os
from pathlib import Path

from fastmcp import FastMCP

from .triggers import TriggerError, TriggerStore

DB_PATH = os.environ.get(
    "TRIGGERS_DB_PATH", str(Path(__file__).resolve().parents[1] / "triggers.sqlite3")
)
# Filled in from TRIGGER_TOKEN/WORKER_WS_URL at tool-call time (not import
# time) so a missing/placeholder env var doesn't crash the gate's own
# startup -- create_webhook_trigger just can't build a full URL yet.
_WORKER_BASE_URL = os.environ.get("WORKER_TRIGGER_BASE_URL", "").rstrip("/")

_store = TriggerStore(DB_PATH)

mcp = FastMCP("nova-triggers")


def _trigger_to_dict(trigger) -> dict:
    return {
        "name": trigger.name, "kind": trigger.kind, "enabled": trigger.enabled,
        "cron_expr": trigger.cron_expr, "message": trigger.message,
        "last_fired_at": trigger.last_fired_at, "next_run_at": trigger.next_run_at,
    }


@mcp.tool
async def create_schedule_trigger(name: str, cron_expression: str, message: str) -> dict:
    """Create a timed trigger: at each time cron_expression describes,
    NOVA dispatches `message` through the exact same path a spoken command
    takes (same policy tiers, same audit log). cron_expression is standard
    5-field cron (minute hour day month weekday), e.g. "0 7 * * *" for
    every day at 7:00. name must be unique among existing triggers."""
    try:
        trigger = await _store.create_schedule(name, cron_expression, message)
    except TriggerError as exc:
        return {"created": False, "error": str(exc)}
    except Exception as exc:  # malformed cron expression, from croniter itself
        return {"created": False, "error": f"invalid cron expression: {exc}"}
    return {"created": True, "trigger": _trigger_to_dict(trigger)}


@mcp.tool
async def create_webhook_trigger(name: str, message: str) -> dict:
    """Create an event trigger: NOVA dispatches `message` the moment a POST
    request arrives at the Worker's /trigger route naming this trigger with
    its own token (both returned here). Reachable from anywhere -- a phone
    shortcut, another service, a doorbell integration -- since the Worker
    is already public. name must be unique among existing triggers."""
    try:
        trigger = await _store.create_webhook(name, message)
    except TriggerError as exc:
        return {"created": False, "error": str(exc)}
    result = {"created": True, "trigger": _trigger_to_dict(trigger), "token": trigger.token}
    if _WORKER_BASE_URL:
        result["webhook_url"] = f"{_WORKER_BASE_URL}/trigger"
        result["example_body"] = {"name": trigger.name, "token": trigger.token}
    else:
        result["note"] = (
            "WORKER_TRIGGER_BASE_URL is not set -- POST {\"name\": ..., \"token\": ...} to your "
            "Worker's own /trigger route, with the shared TRIGGER_TOKEN as a Bearer header."
        )
    return result


@mcp.tool
async def list_triggers() -> dict:
    """List every trigger NOVA has, its kind, whether it's enabled, and
    when it last fired / will next fire. Webhook tokens are never included
    here -- only shown once, at creation."""
    triggers = await _store.list_triggers()
    return {"triggers": [_trigger_to_dict(t) for t in triggers]}


@mcp.tool
async def delete_trigger(name: str) -> dict:
    """Permanently delete a trigger by name. Irreversible -- a schedule
    trigger stops firing immediately; a webhook trigger's token stops
    working immediately."""
    deleted = await _store.delete(name)
    return {"deleted": deleted}


@mcp.tool
async def set_trigger_enabled(name: str, enabled: bool) -> dict:
    """Pause (enabled=false) or resume (enabled=true) a trigger without
    deleting it -- a schedule trigger stops being polled, a webhook
    trigger's token stops being accepted, until re-enabled."""
    changed = await _store.set_enabled(name, enabled)
    return {"changed": changed}


@mcp.tool
async def run_trigger_now(name: str) -> dict:
    """Force a SCHEDULE trigger to fire on the next poll tick (within
    TRIGGER_POLL_INTERVAL_SEC, not instantly), for testing one without
    waiting for its real scheduled time. Does not apply to webhook
    triggers -- those only fire from a real incoming webhook request."""
    ran = await _store.run_now(name)
    return {"queued": ran}


if __name__ == "__main__":
    mcp.run()
