"""Give NOVA a request by typing it, to test it without speaking:

    python -m voice_pc_agent.try_command
    python -m voice_pc_agent.try_command "what time is it" "open Notepad"
    python -m voice_pc_agent.try_command --stop-after 15 "ask Claude to ..."

With no request it only checks that the tools behind the gate start.

Uses the settings in .env, the real models and the real tools, so it really
does what is asked. Phone taps arrive through the relay, which this doesn't
connect to: whatever needs an approval is refused. Settings can be changed for
one run by setting them in the shell first. NOVA itself must not be running."""
from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import sys
import time

import psutil

from .__main__ import make_dispatcher, start_gate
from .approvals import ApprovalManager
from .audit import AuditLog
from .config import Settings, time_limit_problem
from .policy import GATE_UPSTREAM_TOOLS, PolicyEngine
from .run_control import RunControl
from .runner import CommandRunner


def _listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def _children() -> dict[int, str]:
    found = {}
    for process in psutil.Process().children(recursive=True):
        try:
            found[process.pid] = process.name()
        except psutil.Error:
            continue
    return found


async def _try(runner: CommandRunner, audit: AuditLog, request: str, history: list[dict], stop_after: float | None) -> None:
    print(f"\nRequest: {request}", flush=True)
    before, started = _children(), time.monotonic()
    last = await audit.recent(limit=1)
    running = asyncio.create_task(runner.handle(request, history=list(history)))
    stopped = None
    if stop_after is not None:
        done, _ = await asyncio.wait({running}, timeout=stop_after)
        if not done:
            asked = time.monotonic()
            stopped = f"{await runner.stop()} (took {time.monotonic() - asked:.1f} s)"
    result = await running
    print(f"NOVA says: {stopped or result.spoken}")
    print(f"Result: {result.category}, {time.monotonic() - started:.1f} s")
    for row in reversed(await audit.recent(limit=200)):
        if not last or row.id > last[0].id:
            print(f"  {row.action}: {row.decision}, {row.outcome or 'no outcome recorded'}")
    left = sorted(name for pid, name in _children().items() if pid not in before)
    print(f"Started and still running: {', '.join(left) or 'nothing'}", flush=True)
    history.append({"utterance": request, "spoken": result.spoken})


async def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="try_command", description="Give NOVA requests by typing them.")
    parser.add_argument("--stop-after", type=float, metavar="SECONDS", help="stop each request after this long")
    parser.add_argument("requests", nargs="*", metavar="request", help="in quotes; later ones can refer to earlier ones")
    options = parser.parse_args(arguments)
    settings = Settings.from_environment()
    problem = time_limit_problem(settings.workspace, settings.approval_timeout_sec)
    if not settings.enable_gate or problem is not None:
        print(problem or "Set ENABLE_GATE=true first: without it NOVA can only read files.")
        return 2
    if _listening(settings.gate_host, settings.gate_port):
        print(f"Port {settings.gate_port} is in use. Stop NOVA first, then run this again.")
        return 2

    policy, audit, control = PolicyEngine(), AuditLog(settings.audit_db_path), RunControl()
    approvals = ApprovalManager(ntfy_base_url="", ntfy_topic="", approval_token="", worker_approve_url="", timeout_sec=1)
    # No saved recipes: they would answer instead of the model being tested.
    dispatcher = make_dispatcher(settings, policy=policy, audit=audit, approvals=approvals, enable_gate=True)
    runner = CommandRunner(dispatcher, approvals, control)
    print("Starting the tools. This can take a minute or two.", flush=True)
    upstream, gate = await start_gate(
        settings, dispatcher, policy=policy, audit=audit, approvals=approvals, control=control,
    )
    try:
        while not _listening(settings.gate_host, settings.gate_port):
            if gate.done():
                gate.result()
                print("The gate stopped while starting. The log has the reason.")
                return 1
            await asyncio.sleep(0.1)
        logging.getLogger("uvicorn.access").disabled = True  # one line per tool call, mixed into the answers
        found = {tool.name for tool in await upstream.list_tools()}
        missing = [name for name in GATE_UPSTREAM_TOOLS if name not in found]
        print(f"Tools ready: {len(GATE_UPSTREAM_TOOLS) - len(missing)} of {len(GATE_UPSTREAM_TOOLS)}")
        for server in sorted({name.partition("_")[0] for name in missing}):
            gone = [name for name in missing if name.startswith(f"{server}_")]
            every = sum(name.startswith(f"{server}_") for name in GATE_UPSTREAM_TOOLS)
            print(f"  {server}: missing {'all of its tools' if len(gone) == every else ', '.join(gone)}")
        history: list[dict] = []
        for request in options.requests:
            await _try(runner, audit, request, history, options.stop_after)
        return 1 if missing and not options.requests else 0
    finally:
        runner.shut_down()
        await dispatcher.close()
        logging.getLogger("uvicorn.error").disabled = True  # it reports being ended as a crash
        gate.cancel()
        await asyncio.gather(gate, return_exceptions=True)
        await upstream.__aexit__(None, None, None)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
