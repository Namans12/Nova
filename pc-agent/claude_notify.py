"""Claude Code Stop-hook bridge for NOVA's Amazon Echo.

Claude Code sends the hook event as JSON on stdin.  The event is deliberately
consumed but never parsed or logged: only a fixed, short completion message is
sent to the configured Echo, so prompts, responses, and repository contents do
not leave the machine through this hook.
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


async def announce(message: str, *, dry_run: bool) -> int:
    if dry_run:
        print(message)
        return 0

    from voice_pc_agent import echo_server

    # The Amazon API can take close to a minute to authenticate and enqueue
    # speech.  This worker is already detached from Claude, so give that
    # request enough time to finish instead of cancelling it prematurely.
    await asyncio.wait_for(
        echo_server.announce(message, os.environ.get("ECHO_DEVICE_NAME") or None),
        timeout=90.0,
    )
    return 0


def _start_detached_worker() -> None:
    """Start the slow Amazon request outside Claude's hook process."""
    command = [sys.executable, str(Path(__file__).resolve()), "--worker"]
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    else:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Announce Claude Code completion on NOVA's Echo")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    # Claude Code writes the hook JSON to stdin.  Consume it so the hook
    # process never blocks, but intentionally do not inspect or retain it.
    try:
        sys.stdin.buffer.read()
    except OSError:
        pass

    message = os.environ.get("CLAUDE_ECHO_NOTIFICATION", "Claude has finished your task.")
    if not args.dry_run and not args.worker:
        try:
            _start_detached_worker()
        except Exception as exc:
            print(f"NOVA Echo worker start failed: {exc}", file=sys.stderr)
        return 0
    try:
        return asyncio.run(announce(message, dry_run=args.dry_run))
    except Exception as exc:
        # A notification failure must never make Claude Code itself fail.
        print(f"NOVA Echo notification failed: {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
