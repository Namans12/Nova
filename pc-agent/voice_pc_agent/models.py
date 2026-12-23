"""How to start the programs that answer for NOVA: Pi and Claude Code.

What was said, earlier conversation and notes go to them on standard input. On
Windows `pi` is a .CMD file (`claude` can be one too), so whatever is on the
command line passes through cmd.exe, which can cut it at a line break and treat
characters such as & as commands."""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

CLAUDE_TOOL_PREFIX = "mcp__nova-gate__"
_CLAUDE_TOOL_TIMEOUT_MS = 300_000  # as in .pi/mcp.json: longer than an approval plus a tool call
# Keys and other providers would make Claude Code bill an API account instead of
# using the owner's plan. CLAUDECODE is set when NOVA itself was started by it.
_NOT_FOR_CLAUDE = (
    "ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDECODE", "PC_TOKEN", "APPROVAL_TOKEN", "NTFY_TOPIC", "WORKER_WS_URL",
)

# Claude Code replaces a tool result of about 50,000 characters with a preview
# and a file, which it has no tool to open.
CLAUDE_RESULT_LIMIT = 45_000
_AT_RULE = 'In the request and notes, "@ " stands for "@": write it without the space. '


@dataclass(frozen=True)
class Launch:
    argv: list[str]
    stdin: str
    env: dict[str, str] | None = field(default=None, repr=False)  # None: the same as NOVA's
    cwd: Path | None = None  # None: the workspace


def pi_launch(program: str, *, provider: str, model: str, tool_args: list[str], prompt: str) -> Launch:
    # A model like "anthropic/claude-sonnet-5" already names its provider.
    provider_args = [] if "/" in model else ["--provider", provider]
    return Launch([
        program, *provider_args, *(["--model", model] if model else []),
        "--no-session", "--no-context-files", "--no-skills", "--no-prompt-templates",
        *tool_args, "--thinking", "low", "--print",
    ], prompt)


def claude_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = {name: value for name, value in environ.items() if not name.upper().startswith(_NOT_FOR_CLAUDE)}
    env["MCP_TOOL_TIMEOUT"] = str(_CLAUDE_TOOL_TIMEOUT_MS)
    env["ENABLE_TOOL_SEARCH"] = "false"  # it would need one of its own tools
    env["CLAUDE_CODE_MAX_RETRIES"] = "3"  # the default keeps trying for longer than anyone waits for an answer
    return env


def claude_status_launch(program: str, folder: Path, environ: Mapping[str, str]) -> Launch:
    return Launch([program, "auth", "status"], "", claude_env(environ), folder)


def claude_sign_in_problem(status: str) -> str | None:
    """What to say if Claude Code isn't signed in with a plan. A key saved by
    `claude` itself isn't in the environment, so it has to be asked."""
    try:
        answer = json.loads(status)
        signed_in, method = answer["loggedIn"], answer["authMethod"]
    except (ValueError, LookupError, TypeError):
        return _UPDATE
    if not signed_in:
        return _SIGN_IN
    if method not in {"claude.ai", "oauth_token"} or answer.get("apiKeySource"):
        return (
            "Claude Code on the computer is set up with an API key, which would cost extra. Remove the key, or run claude auth "
            "login there and choose your plan."
        )
    return None


def claude_launch(
    program: str, *, model: str, gate_url: str | None, tools: tuple[str, ...], hidden: tuple[str, ...],
    rules: str, prompt: str, folder: Path, environ: Mapping[str, str],
) -> Launch:
    """Claude Code on the owner's plan, with NOVA's gate as its only tools.
    `folder` is for files it reads at the start, and is where it runs: it opens
    any file written as @name in a prompt by itself, without asking the gate."""
    prompt = prompt.replace("@", "@ ")
    servers = {"nova-gate": {"type": "http", "url": gate_url}} if gate_url else {}
    config, rules_file = folder / "gate.json", folder / "rules.txt"
    config.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    rules_file.write_text(rules + _AT_RULE, encoding="utf-8")
    argv = [
        program, "--print", "--output-format", "json",
        "--tools", "",  # none of its own: no shell, no files, no web
        "--restricted", "--strict-mcp-config", "--mcp-config", str(config),  # and none from the owner's settings
        "--permission-mode", "dontAsk", "--permission-prompts", "none",  # anything not listed is refused
        "--no-session-persistence", "--disable-slash-commands", "--no-chrome",
        "--effort", "low", "--system-prompt-file", str(rules_file),
        *(["--model", model] if model else []),
    ]
    if gate_url:
        argv += ["--allowedTools", ",".join(CLAUDE_TOOL_PREFIX + name for name in tools)]
        argv += ["--disallowedTools", ",".join(CLAUDE_TOOL_PREFIX + name for name in hidden)]
    return Launch(argv, prompt, claude_env(environ), folder)


_SIGN_IN = "Claude isn't signed in on the computer. Run claude there once and sign in with your plan."
_UPDATE = "Claude Code on the computer is too old for NOVA. Run claude update there."
_OUT_OF_USE = re.compile(r"(?<!not your )\b(?:usage|session|weekly|opus|sonnet|hour) limit|hit your\b.{0,20}\blimit|out of (?:\w+ )?usage")


def claude_answer(output: str, code: int, errors: str) -> str:
    """What to say, from Claude Code's output."""
    try:
        answer = json.loads(output)
        text, failed = str(answer["result"]), bool(answer["is_error"])
    except (ValueError, LookupError, TypeError):
        text, failed = output, True
    if not failed and code == 0:
        return " ".join(text.split())[:600] or "Claude returned no response."
    logging.error("claude exited %s: %s", code, f"{text.strip()} {errors.strip()}"[:2000])
    reason = f"{text} {errors}".casefold()
    if "/login" in reason or "logged in" in reason or "authenticat" in reason:
        return _SIGN_IN
    if "unknown option" in reason:
        return _UPDATE
    if _OUT_OF_USE.search(reason):
        return "Claude has reached your plan's usage limit. You can say: ask Codex to do it."
    return "Claude is unavailable. The reason is in NOVA's log on the computer."
