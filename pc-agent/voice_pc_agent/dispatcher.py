from __future__ import annotations

import asyncio
import ctypes
import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DispatchResult:
    spoken: str
    category: str


class Dispatcher:
    """Route speech to named local actions or a read-only Pi request."""

    _app_actions = {
        "chrome": "chrome",
        "visual studio code": "code",
        "vs code": "code",
        "spotify": "spotify",
    }

    def __init__(self, workspace: Path, enable_pi_agent: bool) -> None:
        self.workspace = workspace
        self.enable_pi_agent = enable_pi_agent

    async def handle(self, utterance: str) -> DispatchResult:
        normalized = " ".join(utterance.lower().split())
        if re.fullmatch(r"lock (?:the )?(?:pc|computer|workstation)", normalized):
            self._lock_workstation()
            return DispatchResult("Locked the computer.", "lock")

        app_request = normalized.removeprefix("open ")
        if normalized in {"play spotify", "start spotify"}:
            app_request = "spotify"
        app_name = self._app_actions.get(app_request)
        if app_name:
            self._open_app(app_name)
            return DispatchResult(f"Opening {normalized.removeprefix('open ')}.", "open_app")

        codex_prompt = self._codex_prompt(utterance)
        if codex_prompt:
            if not self.enable_pi_agent:
                return DispatchResult("Codex requests are disabled on this computer.", "codex_disabled")
            return DispatchResult(await self._ask_pi(codex_prompt), "codex_read_only")

        return DispatchResult("That command is not in the approved voice allowlist.", "rejected")

    @staticmethod
    def _codex_prompt(utterance: str) -> str | None:
        match = re.match(r"^\s*(?:ask\s+)?codex\s+(?:to\s+)?(.+?)\s*$", utterance, flags=re.IGNORECASE)
        return match.group(1) if match else None

    @staticmethod
    def _lock_workstation() -> None:
        if os.name != "nt":
            raise RuntimeError("Lock workstation is supported only on Windows")
        if not ctypes.windll.user32.LockWorkStation():
            raise OSError("Windows refused to lock the workstation")

    @staticmethod
    def _open_app(app: str) -> None:
        if os.name != "nt":
            raise RuntimeError("Application launch is supported only on Windows")
        target = "spotify:" if app == "spotify" else app
        os.startfile(target)  # noqa: S606 - fixed allowlisted executable aliases only

    async def _ask_pi(self, request: str) -> str:
        policy = (
            "You are responding to a spoken request. Work only in the supplied workspace. "
            "You are read-only: inspect files if needed, but do not propose commands to execute. "
            "Never read or reveal secrets, credentials, .env files, or tokens. "
            "Give a concise, spoken-friendly answer under 90 words. Request: "
        )
        process = await asyncio.create_subprocess_exec(
            "pi",
            "--provider", "openai-codex",
            "--no-session",
            "--no-context-files",
            "--no-extensions",
            "--no-skills",
            "--no-prompt-templates",
            "--tools", "read,grep,find,ls",
            "--thinking", "low",
            "--print",
            policy + request,
            cwd=self.workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=75)
        except TimeoutError:
            process.kill()
            await process.communicate()
            return "Codex did not finish in time."
        if process.returncode != 0:
            return "Codex is unavailable. Check the Pi login on the computer."
        answer = " ".join(stdout.decode("utf-8", errors="replace").split())
        return answer[:600] if answer else "Codex returned no response."
