from __future__ import annotations

import sys
import os
import shutil
from pathlib import Path

from fastmcp import Client, FastMCP
from fastmcp.server import create_proxy

from ..approvals import ApprovalManager
from ..audit import AuditLog
from ..policy import PolicyEngine
from ..run_control import RunControl
from ..screen_check import ScreenCheck
from ..screen_steps import add_steps_tool
from .middleware import PolicyGateMiddleware, UpstreamSessionSerializer

_PC_AGENT_ROOT = Path(__file__).resolve().parents[2]
_NODE_EXE = shutil.which("node") or str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe")
_NPM_MODULE_ROOT = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules"
_DESKTOP_COMMANDER_JS = _NPM_MODULE_ROOT / "@wonderwhy-er" / "desktop-commander" / "dist" / "index.js"
_SEARXNG_JS = _NPM_MODULE_ROOT / "mcp-searxng" / "dist" / "cli.js"

# Desktop Commander's own bin name, installed globally via
# `npm install -g @wonderwhy-er/desktop-commander` (verified installed and
# working 2026-08-08). Windows-MCP runs from its own dedicated Python 3.14
# venv (windows-mcp-venv, installed 2026-08-08 -- windows-mcp requires
# Python >=3.14, separate from this project's main .venv) via its console
# script's absolute path, since it isn't on PATH. cogmem runs in-repo (task
# #5, voice_pc_agent/cogmem_server.py wrapping the cogmem-llm submodule) via
# `-m`, using the SAME interpreter this gate itself is running under
# (sys.executable) since cogmem-llm's only real dependency (numpy) is
# already installed into this project's main .venv, not a separate one.
#
# The dict key ("desktop-commander", "windows-mcp", "cogmem", "searxng",
# "duckduckgo", "echo", "nova-actions", "nova-triggers") is the server
# prefix FastMCP's create_proxy() puts on every tool name once two or more
# servers are mounted at once -- verified live 2026-08-08 (see policy.py's
# GATE_UPSTREAM_TOOLS comment). Renaming a key here means updating every
# matching prefix constant in policy.py too.
def _build_upstream_servers(*, searxng_url: str) -> dict:
    return {
        "mcpServers": {
            "desktop-commander": {
                # Do not launch the npm .cmd shim: it inserts cmd.exe and a
                # console host on Windows. FastMCP's stdio transport applies
                # CREATE_NO_WINDOW to this direct Node process.
                "command": _NODE_EXE,
                "args": [str(_DESKTOP_COMMANDER_JS)],
            },
            "windows-mcp": {
                "command": str(_PC_AGENT_ROOT / "windows-mcp-venv" / "Scripts" / "windows-mcp.exe"),
                "args": ["serve", "--transport", "stdio"],
            },
            "cogmem": {
                "command": sys.executable,
                "args": ["-m", "voice_pc_agent.cogmem_server"],
                "cwd": str(_PC_AGENT_ROOT),
                # Child servers get only a few standard variables, so settings
                # from .env have to be passed on by name.
                "env": {
                    name: os.environ[name]
                    for name in ("OLLAMA_EMBED_URL", "OLLAMA_EMBED_MODEL", "COGMEM_DB") if os.environ.get(name)
                },
            },
            # mcp-searxng, installed globally via `npm install -g
            # mcp-searxng` (verified installed and working 2026-08-08). Talks
            # to NOVA's own self-hosted SearXNG container (searxng/
            # docker-compose.yml) over its JSON API -- SEARXNG_URL is the one
            # env var its own README names, confirmed live, not guessed.
            "searxng": {
                # Same direct-entrypoint treatment as desktop-commander.
                "command": _NODE_EXE,
                "args": [str(_SEARXNG_JS)],
                "env": {"SEARXNG_URL": searxng_url},
            },
            # duckduckgo-mcp-server, installed into this project's own .venv
            # via `pip install duckduckgo-mcp-server` (verified installed and
            # working 2026-08-08, including with the SearXNG container
            # deliberately stopped, proving it needs zero infrastructure of
            # its own -- the actual fallback property, not just a claim).
            "duckduckgo": {
                "command": str(_PC_AGENT_ROOT / ".venv" / "Scripts" / "duckduckgo-mcp-server.exe"),
                "args": [],
            },
            # NOVA's own thin aioamazondevices wrapper (task #10) -- runs
            # in-repo the same way cogmem does, same interpreter, no separate
            # venv needed. Never crashes on missing registration; its own
            # tools report a clean "not registered yet" error instead (see
            # echo_server.py) so the gate itself still comes up fine before
            # register_echo.py has ever been run.
            "echo": {
                "command": sys.executable,
                "args": ["-m", "voice_pc_agent.echo_server"],
                "cwd": str(_PC_AGENT_ROOT),
            },
            # NOVA's own narrow Tier-0 action tools (lock/launch_app/
            # get_time) -- added when dispatcher.py's hardcoded fast-path
            # matching for these same three intents was removed in favor of
            # routing every utterance through Codex. Runs in-repo the same
            # way cogmem/echo do, same interpreter.
            "nova-actions": {
                "command": sys.executable,
                "args": ["-m", "voice_pc_agent.actions_server"],
                "cwd": str(_PC_AGENT_ROOT),
            },
            # Phase 3: trigger management (create/list/enable/delete). Runs
            # in-repo the same way, but touches a DIFFERENT process's worth
            # of state than __main__.py's own TriggerScheduler -- both share
            # only the triggers.sqlite file, never an in-memory object. See
            # triggers_server.py's module docstring for why it can't fire a
            # trigger directly.
            "nova-triggers": {
                "command": sys.executable,
                "args": ["-m", "voice_pc_agent.triggers_server"],
                "cwd": str(_PC_AGENT_ROOT),
            },
        },
    }


async def _connect_persistent_upstream_client(*, searxng_url: str) -> Client:
    """Connect once to all six upstream servers and hold the connection open
    for the gate's entire lifetime.

    Measured live against the real running gate: create_proxy() given a raw
    MCPConfig dict wraps it in a ProxyClient and calls ProxyClient.new() for
    EVERY incoming request (fastmcp/server/providers/proxy.py's
    _create_client_factory, the "not a Client" branch) -- a deliberate
    safety default to avoid one caller's context leaking into another's.
    Three back-to-back fresh connections against the live gate each cost
    ~55s (connect ~28s + list_tools ~26s, no warm-up benefit across
    repeats) -- larger than every other latency source found this session
    combined, and paid on every single Pi invocation, since Pi runs
    `--no-session` and is a fresh subprocess every time.

    `_create_client_factory` has a second branch: given an ALREADY-CONNECTED
    Client whose exact type is NOT ProxyClient, it reuses that one client for
    every future request instead of creating a fresh one -- logged as
    "reusing existing session for all requests. This may cause context
    mixing in concurrent scenarios." That branch is deliberately what we
    want, and the "concurrent scenarios" risk it warns about is exactly what
    UpstreamSessionSerializer (middleware.py) exists to close: one lock per
    upstream, so two requests can never interleave on this shared session.

    A plain Client, not ProxyClient, is used specifically to land on that
    branch (`type(client) is ProxyClient` is checked with strict identity,
    so a plain Client skips the ProxyClient-specific fresh-session branch).
    The cost is losing ProxyClient's default roots/sampling/elicitation/log
    forwarding -- not used here: Pi only calls tools through this gate, and
    desktop-commander's own log notifications already fail Pydantic
    validation today regardless (a separate, pre-existing, lower-priority
    issue), so there is no forwarding behavior this trades away in practice.
    """
    client = Client(_build_upstream_servers(searxng_url=searxng_url), name="nova-gate-upstream")
    await client.__aenter__()
    return client


def build_gate(
    *, policy: PolicyEngine, audit: AuditLog, approvals: ApprovalManager, upstream_client: Client,
    control: RunControl, dry_run: bool = False, screen: ScreenCheck | None = None,
) -> FastMCP:
    """Build NOVA's gate: a FastMCP server that proxies Desktop Commander's,
    Windows-MCP's, cogmem's, web search's (SearXNG + DuckDuckGo), and
    proactive Echo speech's tools, with every call passing through
    PolicyGateMiddleware first. This is
    Layer B from spec.md section 5c, made real -- Pi (via pi-mcp-extension)
    and later Claude both connect to this gate over HTTP and never see the
    real upstream servers directly.

    `upstream_client` must already be connected (see
    _connect_persistent_upstream_client) -- create_proxy() checks
    `client.is_connected()` at call time and picks its client-reuse strategy
    based on that, so build_gate() itself stays synchronous and the actual
    connecting happens once, before this is called.
    """
    proxy = create_proxy(upstream_client, name="nova-gate")
    add_steps_tool(proxy)
    # Order matters: FastMCP builds its chain with reversed(self.middleware),
    # so the first one registered is the OUTERMOST. Policy (which can park a
    # call for a two-minute approval tap) must sit outside the serializer, or
    # one pending approval would hold that upstream's lock and stall every
    # other call to it. See UpstreamSessionSerializer's docstring.
    proxy.add_middleware(PolicyGateMiddleware(policy, audit, approvals, control, dry_run=dry_run, screen=screen))
    proxy.add_middleware(UpstreamSessionSerializer(control))
    return proxy
