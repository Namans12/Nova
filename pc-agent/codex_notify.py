"""Codex turn-ended notification bridge for NOVA's Amazon Echo.

Codex invokes the command configured by the user-level ``notify`` setting and
passes a JSON event payload on stdin.  We deliberately announce only a short
completion message, never the prompt or model output: Codex responses can
contain source code, private repository data, or credentials.

This file is intentionally a standalone entry point so it also works when
Codex is launched from another project.  It loads this project's ignored
``.env`` only to discover the Echo target and then reuses the existing
stored-session Echo client.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv


PC_AGENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PC_AGENT_DIR.parent
load_dotenv(PC_AGENT_DIR / ".env")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

LEGACY_NOTIFY_EXE = os.environ.get(
    "CODEX_LEGACY_NOTIFY_EXE",
    r"C:\Users\naman\AppData\Local\OpenAI\Codex\runtimes\cua_node\f1bf3cd3a5929acd\bin\node_modules\@oai\sky\bin\windows\codex-computer-use.exe",
)


async def _announce(message: str, *, dry_run: bool) -> int:
    if dry_run:
        print(message)
        return 0

    from voice_pc_agent import echo_server

    await echo_server.announce(message, os.environ.get("ECHO_DEVICE_NAME") or None)
    return 0


def _forward_legacy_notify(event: str, payload: bytes) -> None:
    """Preserve Codex's pre-existing native turn-ended notifier when it is
    still installed.  This bridge adds Echo without silently removing the
    desktop notification behavior already configured on this machine."""
    executable = Path(LEGACY_NOTIFY_EXE)
    if not executable.exists():
        return
    try:
        subprocess.run(
            [str(executable), event], input=payload, capture_output=True,
            check=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        # The Echo notification remains independent of this cosmetic/native
        # notifier; a missing or stale Codex runtime must not block it.
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Announce Codex turn completion on NOVA's Echo")
    parser.add_argument("event", nargs="?", default="turn-ended")
    # Keep accepting extra positional data in case a future Codex build puts
    # its JSON payload on argv instead of stdin.  We never inspect that data.
    parser.add_argument("payload", nargs="*")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    # Codex may send other notification event names in the future.  This
    # bridge is intentionally scoped to completed turns only.
    event = "turn-ended" if args.event.lstrip().startswith("{") else args.event
    if event != "turn-ended":
        return 0

    # Consume stdin so the parent can finish writing its JSON payload without
    # blocking.  The payload is intentionally not parsed or logged, but is
    # forwarded unchanged to Codex's former native notifier below.
    try:
        payload = sys.stdin.buffer.read()
    except OSError:
        payload = b""

    if not args.dry_run:
        _forward_legacy_notify(event, payload)

    message = os.environ.get("CODEX_ECHO_NOTIFICATION", "Codex has finished your task.")
    try:
        return asyncio.run(_announce(message, dry_run=args.dry_run))
    except Exception as exc:
        # A notification failure must never make Codex itself look failed.
        print(f"NOVA Echo notification failed: {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
