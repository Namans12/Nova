from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from dotenv import load_dotenv

# Time limits that have to nest, so the gate always answers before Pi gives up
# on it. Phone approval is APPROVAL_TIMEOUT_SEC; Pi's side is
# requestTimeoutMs in .pi/mcp.json.
TOOL_CALL_LIMIT_SEC = 120.0  # one gate tool call, once approved
RUN_LIMIT_SEC = 150.0  # one gated Pi run, not counting approval waits
_PI_MCP_DEFAULT_TIMEOUT_MS = 30000  # pi-mcp-extension 1.5.0, src/config.ts


def time_limit_problem(workspace: Path, approval_sec: float) -> str | None:
    """Why the configured limits would break approvals, or None if they nest.

    If Pi stops waiting first, the model is told a call failed while the gate
    can still go on to run it."""
    path = workspace / ".pi" / "mcp.json"
    if not path.is_file():
        path = Path.home() / ".pi" / "agent" / "mcp.json"  # what the extension falls back to
    if not path.is_file():
        return None  # Pi loads no gate tools from here, so there is nothing to outlast.
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        # Only the shared setting counts: the extension accepts a per-server
        # requestTimeoutMs but never uses it (src/tool-bridge.ts).
        client_sec = config.get("settings", {}).get("requestTimeoutMs", _PI_MCP_DEFAULT_TIMEOUT_MS) / 1000
    except (OSError, ValueError, AttributeError, TypeError) as error:
        return f"{path} could not be read ({error})"
    needed = approval_sec + TOOL_CALL_LIMIT_SEC
    if needed < client_sec:
        return None
    return (
        f"requestTimeoutMs in {path} is {client_sec:.0f} s, but an approval ({approval_sec:.0f} s) plus a "
        f"tool call ({TOOL_CALL_LIMIT_SEC:.0f} s) can take {needed:.0f} s"
    )


def screen_check_mode(text: str) -> str:
    mode = text.strip().lower()
    if mode in {"", "off", "false", "0", "no"}:
        return "off"
    if mode in {"log", "on"}:
        return mode
    if mode not in {"true", "1", "yes"}:
        # A typo in a safety setting should not quietly turn it off.
        logging.error("SCREEN_CHECK is %r, but only off, log and on are known. Using on.", text)
    return "on"


@dataclass(frozen=True)
class Settings:
    worker_ws_url: str
    pc_token: str
    google_home_name: str
    lan_ip: str
    media_port: int
    workspace: Path
    enable_pi_agent: bool
    worker_approve_url: str
    ntfy_base_url: str
    ntfy_topic: str
    approval_token: str
    approval_timeout_sec: float
    audit_db_path: Path
    enable_command_recipes: bool
    recipe_db_path: Path
    gate_host: str
    gate_port: int
    enable_gate: bool
    stop_hotkey: str
    dry_run: bool
    screen_check: str
    enable_auto_memory: bool
    memory_min_similarity: float
    searxng_url: str
    enable_local_wake_word: bool
    wakeword_model_path: str
    wakeword_fallback_name: str
    wakeword_threshold: float
    whisper_model: str
    whisper_device: str
    whisper_compute_type: str
    pi_provider: str
    pi_model: str
    enable_local_model: bool
    local_model_provider: str
    local_model: str
    navigation_model: str
    claude_model: str
    antigravity_model: str
    keep_model_ready: bool
    enable_triggers: bool
    triggers_db_path: Path
    trigger_poll_interval_sec: float
    enable_cast_speaker: bool
    enable_codex_echo_tools: bool
    echo_device_name: str

    @classmethod
    def from_environment(cls) -> "Settings":
        load_dotenv()
        worker_ws_url = os.environ.get("WORKER_WS_URL", "")
        pc_token = os.environ.get("PC_TOKEN", "")
        parsed_ws_url = urlparse(worker_ws_url)
        if parsed_ws_url.scheme != "wss":
            raise ValueError("WORKER_WS_URL must be a wss:// URL")
        if len(pc_token) < 24:
            raise ValueError("PC_TOKEN is missing or too short")

        workspace = Path(os.environ.get("VOICE_WORKSPACE", "")).expanduser().resolve()
        if not workspace.is_dir():
            raise ValueError("VOICE_WORKSPACE must name an existing directory")

        media_port = int(os.environ.get("MEDIA_PORT", "8765"))
        if not 1024 <= media_port <= 65535:
            raise ValueError("MEDIA_PORT must be between 1024 and 65535")

        # The Worker's /approve endpoint lives on the same host as
        # WORKER_WS_URL, just over HTTPS instead of WSS. Derive it instead of
        # taking a second URL, so the two can never point at different
        # deployments by accident.
        worker_approve_url = urlunparse(parsed_ws_url._replace(scheme="https", path="/approve"))

        ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
        approval_token = os.environ.get("APPROVAL_TOKEN", "").strip()
        # Approvals are off by default (ntfy_topic empty). Tier-1 actions
        # then fail closed with "approvals aren't set up yet" rather than
        # silently allowing or hanging -- see policy.py / dispatcher.py.
        # If a topic IS configured, a token to authenticate the Worker's
        # /approve endpoint must be too, or anyone who finds the topic name
        # could approve NOVA's actions.
        if ntfy_topic and len(approval_token) < 16:
            raise ValueError("APPROVAL_TOKEN is required (and must be a real secret) when NTFY_TOPIC is set")

        # How close a note must be to count; `python -m voice_pc_agent.memory_check` measures it.
        memory_min_similarity = float(os.environ.get("MEMORY_MIN_SIMILARITY") or "0.6")
        if not 0 < memory_min_similarity < 1:
            raise ValueError("MEMORY_MIN_SIMILARITY must be between 0 and 1")

        enable_local_model = os.environ.get("ENABLE_LOCAL_MODEL", "false").lower() == "true"
        navigation_model = (os.environ.get("NAVIGATION_MODEL") or "codex").strip().lower()
        if navigation_model not in {"codex", "claude", "antigravity", "ollama"}:
            raise ValueError("NAVIGATION_MODEL must be codex, claude, antigravity or ollama")
        if navigation_model == "ollama" and not enable_local_model:
            raise ValueError("NAVIGATION_MODEL=ollama also needs ENABLE_LOCAL_MODEL=true")

        return cls(
            worker_ws_url=worker_ws_url,
            pc_token=pc_token,
            google_home_name=os.environ.get("GOOGLE_HOME_NAME", "").strip(),
            lan_ip=os.environ.get("LAN_IP", "").strip(),
            media_port=media_port,
            workspace=workspace,
            enable_pi_agent=os.environ.get("ENABLE_PI_AGENT", "false").lower() == "true",
            worker_approve_url=worker_approve_url,
            ntfy_base_url=os.environ.get("NTFY_BASE_URL", "https://ntfy.sh").rstrip("/"),
            ntfy_topic=ntfy_topic,
            approval_token=approval_token,
            approval_timeout_sec=float(os.environ.get("APPROVAL_TIMEOUT_SEC", "120")),
            audit_db_path=Path(os.environ.get("AUDIT_DB_PATH", "audit-log.sqlite3")),
            # Store only successfully completed, safe NOVA action recipes
            # locally. This saves future LLM startup for exact repeats while
            # never caching arbitrary shell commands, web answers, or Codex
            # output. Set false to disable the feature without deleting its DB.
            enable_command_recipes=os.environ.get("ENABLE_COMMAND_RECIPES", "true").lower() == "true",
            recipe_db_path=Path(os.environ.get("RECIPE_DB_PATH", "command-recipes.sqlite3")),
            gate_host=os.environ.get("GATE_HOST", "127.0.0.1"),
            gate_port=int(os.environ.get("GATE_PORT", "8790")),
            # Off by default, same convention as ENABLE_PI_AGENT: the gate
            # spawns Desktop Commander (and, later, Windows-MCP) as real
            # subprocesses with real device access the moment it starts, so
            # it should not come up silently just because someone ran
            # `python -m voice_pc_agent` without reading what changed.
            enable_gate=os.environ.get("ENABLE_GATE", "false").lower() == "true",
            # Reads really happen; anything that would change something is
            # only described and logged.
            dry_run=os.environ.get("NOVA_DRY_RUN", "false").lower() == "true",
            # Looks at what is under each click before it happens
            # (screen_check.py). "log" only records what "on" would ask.
            screen_check=screen_check_mode(os.environ.get("SCREEN_CHECK", "off")),
            # Looks up notes before each model request and notes down what it
            # did afterwards (memory.py). "Remember that ..." works without it.
            enable_auto_memory=os.environ.get("ENABLE_AUTO_MEMORY", "false").lower() == "true",
            memory_min_similarity=memory_min_similarity,
            # Ends the current command from any window (runner.py). Blank
            # turns it off.
            stop_hotkey=os.environ.get("STOP_HOTKEY", "ctrl+alt+backspace").strip(),
            # Task #6: NOVA's own self-hosted SearXNG container (searxng/
            # docker-compose.yml), not a third-party API. Defaults to the
            # port that setup actually verified free and used (8080) so a
            # fresh checkout works without configuring anything, but stays
            # overridable in case that port is taken on a given machine.
            searxng_url=os.environ.get("SEARXNG_URL", "http://127.0.0.1:8080").rstrip("/"),
            # Task #17: off by default, same convention as every other
            # capability -- this opens a real microphone the moment it
            # starts. wakeword_model_path defaults to where the real
            # trained "Nova" model goes once Colab training finishes;
            # until that file exists, wakeword.resolve_wakeword_model()
            # falls back to wakeword_fallback_name (a bundled pretrained
            # model) so the pipeline is testable immediately.
            enable_local_wake_word=os.environ.get("ENABLE_LOCAL_WAKE_WORD", "false").lower() == "true",
            wakeword_model_path=os.environ.get(
                "WAKEWORD_MODEL_PATH", str(Path("wakeword-models") / "nova.onnx"),
            ),
            wakeword_fallback_name=os.environ.get("WAKEWORD_FALLBACK_NAME", "hey_jarvis"),
            wakeword_threshold=float(os.environ.get("WAKEWORD_THRESHOLD", "0.5")),
            whisper_model=os.environ.get("WHISPER_MODEL", "base.en"),
            whisper_device=os.environ.get("WHISPER_DEVICE", "cpu"),
            whisper_compute_type=os.environ.get("WHISPER_COMPUTE_TYPE", "int8"),
            # Which model Pi actually calls for the codex_read_only fallback.
            # PI_MODEL empty (the default) means "let PI_PROVIDER pick its
            # own default model" -- no --model flag passed at all, exactly
            # the pre-existing behavior before this was configurable.
            pi_provider=os.environ.get("PI_PROVIDER", "openai-codex"),
            pi_model=os.environ.get("PI_MODEL", ""),
            # Local Qwen is an opt-in, non-coding assistant provider. Explicit
            # "ask Codex" requests remain on pi_provider/pi_model.
            enable_local_model=enable_local_model,
            local_model_provider=os.environ.get("LOCAL_MODEL_PROVIDER", "ollama"),
            local_model=os.environ.get("LOCAL_MODEL", "qwen3:4b-instruct"),
            navigation_model=navigation_model,
            claude_model=os.environ.get("CLAUDE_MODEL", "sonnet").strip(),
            antigravity_model=os.environ.get("ANTIGRAVITY_MODEL", "").strip(),
            keep_model_ready=os.environ.get("KEEP_MODEL_READY", "false").strip().lower() == "true",
            # Phase 3: off by default, same convention as every other
            # capability. Enabling this starts a background poll loop AND
            # accepts webhook_trigger relay messages (see __main__.py) --
            # both are inert until at least one trigger is actually created
            # (via the nova-triggers gate tools), same as the gate itself
            # being on with no upstream tools called yet.
            enable_triggers=os.environ.get("ENABLE_TRIGGERS", "false").lower() == "true",
            triggers_db_path=Path(os.environ.get("TRIGGERS_DB_PATH", "triggers.sqlite3")),
            trigger_poll_interval_sec=float(os.environ.get("TRIGGER_POLL_INTERVAL_SEC", "30")),
            # Answers now follow the channel they arrived on -- the laptop
            # speaks for mic/trigger requests, the Echo speaks for Alexa
            # ones (local_voice.py). The Chromecast path still works and is
            # still tested, it's just off by default now: it was the source
            # of mDNS discovery lag, an app quit/relaunch, a
            # PAUSED-not-PLAYING quirk and a retry wrapper on every answer.
            enable_cast_speaker=os.environ.get("ENABLE_CAST_SPEAKER", "false").lower() == "true",
            # Codex could call echo_speak/echo_announce itself, so it
            # sometimes announced its own answer on the Echo while the
            # dispatcher separately spoke that same answer somewhere else
            # (confirmed in the audit log). Off by default; turn on only to
            # get explicit "announce X on the Echo" requests back.
            enable_codex_echo_tools=os.environ.get("ENABLE_CODEX_ECHO_TOOLS", "false").lower() == "true",
            # Which Echo answers an Alexa-originated request, and receives
            # the away-ping. Blank means echo_server picks the first device
            # it finds -- fine for a single-Echo household.
            echo_device_name=os.environ.get("ECHO_DEVICE_NAME", "").strip(),
        )
