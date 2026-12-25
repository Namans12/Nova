"""How to start the programs that answer for NOVA: Pi, Claude Code and Google Antigravity.

What was said, earlier conversation and notes go to them on standard input. On
Windows `pi` is a .CMD file (`claude` can be one too), so whatever is on the
command line passes through cmd.exe, which can cut it at a line break and treat
characters such as & as commands."""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

CLAUDE_TOOL_PREFIX = "mcp__nova-gate__"
ANTIGRAVITY_TOOL_PREFIX = "mcp_nova-gate_"
_TOOL_TIMEOUT_SEC = 300  # as in .pi/mcp.json: longer than an approval plus a tool call
_NOVA_SECRETS = ("PC_TOKEN", "APPROVAL_TOKEN", "NTFY_TOPIC", "WORKER_WS_URL")
# Keys and other providers would make Claude Code bill an API account instead of
# using the owner's plan. CLAUDECODE is set when NOVA itself was started by it.
_NOT_FOR_CLAUDE = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDECODE", *_NOVA_SECRETS)
_NOT_FOR_ANTIGRAVITY = ("GEMINI_", "GOOGLE_", "AGY_ADC_", *_NOVA_SECRETS)

# Claude Code replaces a tool result of about 50,000 characters with a preview
# and a file, which it has no tool to open.
CLAUDE_RESULT_LIMIT = 45_000
# Antigravity leaves out the middle of one over about 10,000 bytes.
ANTIGRAVITY_RESULT_LIMIT = 9_000
_AT_RULE = 'In the request and notes, "@ " stands for "@": write it without the space. '


@dataclass(frozen=True)
class Launch:
    argv: list[str]
    env: dict[str, str] | None = field(default=None, repr=False)  # None: the same as NOVA's
    cwd: Path | None = None  # None: the workspace


def what_to_send(app: str, prompt: str) -> str:
    """The request as the program reads it. All three load everything before
    they read this, so they can be started before there is a request."""
    if app == "pi":
        return prompt
    content = prompt.replace("@", "@ ")  # they open files written as @name by themselves
    message = {"type": "user", "message": {"role": "user", "content": content}}
    if app == "antigravity":
        message = {"event": "user", "message": {"content": content}}
    return json.dumps(message) + "\n"


def pi_launch(program: str, *, provider: str, model: str, tool_args: list[str]) -> Launch:
    # A model like "anthropic/claude-sonnet-5" already names its provider.
    provider_args = [] if "/" in model else ["--provider", provider]
    return Launch([
        program, *provider_args, *(["--model", model] if model else []),
        "--no-session", "--no-context-files", "--no-skills", "--no-prompt-templates",
        *tool_args, "--thinking", "low", "--print",
    ])


def _without(environ: Mapping[str, str], names: tuple[str, ...]) -> dict[str, str]:
    return {name: value for name, value in environ.items() if not name.upper().startswith(names)}


def claude_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = _without(environ, _NOT_FOR_CLAUDE)
    env["MCP_TOOL_TIMEOUT"] = str(_TOOL_TIMEOUT_SEC * 1000)
    env["ENABLE_TOOL_SEARCH"] = "false"  # it would need one of its own tools
    env["CLAUDE_CODE_MAX_RETRIES"] = "3"  # the default keeps trying for longer than anyone waits for an answer
    return env


def claude_status_launch(program: str, folder: Path, environ: Mapping[str, str]) -> Launch:
    return Launch([program, "auth", "status"], claude_env(environ), folder)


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
    rules: str, folder: Path, environ: Mapping[str, str],
) -> Launch:
    """Claude Code on the owner's plan, with NOVA's gate as its only tools.
    `folder` is for files it reads at the start, and is where it runs: it opens
    any file written as @name in a prompt by itself, without asking the gate."""
    servers = {"nova-gate": {"type": "http", "url": gate_url}} if gate_url else {}
    config, rules_file = folder / "gate.json", folder / "rules.txt"
    config.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    rules_file.write_text(rules + _AT_RULE, encoding="utf-8")
    argv = [
        program, "--print", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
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
    return Launch(argv, claude_env(environ), folder)


_SIGN_IN = "Claude isn't signed in on the computer. Run claude there once and sign in with your plan."
_UPDATE = "Claude Code on the computer is too old for NOVA. Run claude update there."
_OUT_OF_USE = re.compile(r"(?<!not your )\b(?:usage|session|weekly|opus|sonnet|hour) limit|hit your\b.{0,20}\blimit|out of (?:\w+ )?usage")


def claude_answer(output: str, code: int, errors: str) -> str:
    """What to say, from Claude Code's output: one JSON event on each line."""
    answer: dict = {}
    other = []  # what isn't an event; events can quote web pages
    for line in output.splitlines():
        try:
            event = json.loads(line)
            if event.get("type", "result") == "result":
                answer = event
        except (ValueError, AttributeError):
            other.append(line)
    failed = answer.get("is_error") is not False
    text = str(answer.get("result") or answer.get("errors") or ("" if not failed else "\n".join(other)))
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


def antigravity_problem(home: Path) -> str | None:
    """What to say if Antigravity is set up to bill a Google Cloud project."""
    try:
        saved = (home / ".gemini/antigravity-cli/settings.json").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None  # nothing saved yet
    if re.search(r'"gcp"\s*:\s*\{\s*"', saved):
        return (
            "Antigravity on the computer uses a Google Cloud project, which would cost extra. Run agy there, sign in with "
            "your Google account, and remove the gcp part from its settings file."
        )
    return None


def _refuse(windows: bool) -> str:
    """A command that answers "deny" to Antigravity, which runs it in cmd.exe or sh."""
    answer = json.dumps({"decision": "deny", "reason": "Only the nova-gate tools may be used."})
    return f"echo {answer}" if windows else f"echo '{answer}'"


def _all_but(prefix: str) -> str:
    """A pattern for whole names that don't start with `prefix`. Antigravity's
    patterns can't say "not" about more than one character."""
    return "|".join(f"{prefix[:at]}(?:[^{letter}].*)?" for at, letter in enumerate(prefix))


def antigravity_launch(
    program: str, *, model: str, gate_url: str | None, tools: tuple[str, ...], rules: str, folder: Path,
    environ: Mapping[str, str],
) -> Launch:
    """Antigravity on the owner's Google plan, with NOVA's gate as its only tools.

    An agent file in `folder` replaces its own tools and the owner's connectors
    with the gate; without that file it refuses to start. The owner's saved
    permissions still apply, so the settings and the hook also refuse the rest."""
    server = {
        "name": "nova-gate", "serverUrl": gate_url, "timeoutSeconds": _TOOL_TIMEOUT_SEC, "enabledTools": list(tools),
        "tools": {name: {"eager": True} for name in tools},  # otherwise it has to look each one up first
    }
    # JSON is also valid in the YAML at the top of an agent file.
    servers = f"mcpServers:\n  - {json.dumps(server)}\n" if gate_url else ""
    settings = {
        "permissions": {
            "allow": ["mcp(nova-gate/*)"] if gate_url else [],
            "deny": [f"{action}(*)" for action in ("command", "read_file", "write_file", "read_url", "execute_url", "download_url")],
        },
        "toolPermission": "request-review", "agentMode": "",
        "useG1Credits": False, "modelProvider": "",  # only the plan: no credits, no API key
        "trustedWorkspaces": sorted({str(folder), str(folder.resolve())}),
    }
    hooks = {"nova-lock": {"PreToolUse": [{
        "matcher": _all_but(ANTIGRAVITY_TOOL_PREFIX),
        "hooks": [{"type": "command", "command": _refuse(os.name == "nt"), "timeout": 10}],
    }]}}
    (folder / ".agents/agents").mkdir(parents=True)
    (folder / ".agents/agents/nova.md").write_text(
        "---\nname: nova\ndescription: NOVA\nexcludeDefaultComponents: true\nsubagent: false\n"
        f"{servers}---\n\n{rules}{_AT_RULE}\n", encoding="utf-8", newline="\n",
    )
    (folder / ".agents/hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    (folder / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    argv = [
        program, "--agent", "nova", "--settings", str(folder / "settings.json"),
        "--input-format", "stream-json", "--output-format", "stream-json",
        "--disable-slash-commands", "--no-server", *(["--model", model] if model else ["--effort", "low"]),  # a model's name includes its effort
    ]
    env = _without(environ, _NOT_FOR_ANTIGRAVITY)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"  # not in the middle of a command
    return Launch(argv, env, folder)


def antigravity_answer(output: str, code: int, errors: str) -> str:
    """What to say, from Antigravity's output: one JSON event on each line."""
    result: dict = {}
    other = []  # what isn't an event; events can quote web pages
    for line in output.splitlines():
        try:
            event = json.loads(line)
            if event["event"] == "result":
                result = dict(event["result"])
        except (ValueError, LookupError, TypeError):
            other.append(line)
    text = " ".join(str(result.get("response") or "").split())
    denied = [action for action in result.get("denied_actions") or [] if "nova-gate" in str(action).casefold()]
    if denied:
        logging.error("agy refused NOVA's tools: %s", denied)
        return "A permission rule saved in Antigravity on the computer blocks NOVA's tools. Remove its rules about MCP there."
    if code == 0 and result.get("status") == "SUCCESS":
        return text[:600] or "Antigravity returned no response."
    reason = str(result.get("error") or "") or "\n".join([*other, errors])
    logging.error("agy exited %s: %s", code, f"{text} {reason.strip()}"[:2000])
    reason = reason.casefold()
    if "authentication required" in reason or "not logged in" in reason:
        return "Antigravity isn't signed in on the computer. Run agy there once and sign in with your Google account."
    if "unknown agent" in reason or "provided but not defined" in reason or "unknown flag" in reason:
        return "Antigravity on the computer is too old for NOVA. Run agy update there."
    if re.search(r"quota|resource.?exhausted|usage limit", reason):
        return "Antigravity has reached your plan's usage limit. You can say: ask Codex to do it."
    return "Antigravity is unavailable. The reason is in NOVA's log on the computer."
