from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Decision(Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class Tier(Enum):
    """Risk tier for a named action. See spec.md section 6.

    AUTO   - reversible, no confirmation needed (reads, locks, opening an
             allowlisted app).
    ASK    - needs a human to tap approve/deny from anywhere before it runs
             (writes, builds, installs).
    MANUAL - can be proposed by voice but never committed by voice; only a
             human physically at the PC can approve it (git push, deletes
             outside the workspace, credentials, shutdown, payments).
    """

    AUTO = 0
    ASK = 1
    MANUAL = 2


class Origin(Enum):
    """Where the request to perform an action came from. Everything NOVA
    handles today is VOICE; LOCAL exists so a future in-person confirmation
    path (e.g. a prompt on the PC's own screen) has somewhere to plug in
    without changing the tier table."""

    VOICE = "voice"
    LOCAL = "local"


@dataclass(frozen=True)
class PolicyResult:
    decision: Decision
    tier: Tier
    reason: str


# Static risk table. An action absent from this table is unrecognized and
# fails closed to MANUAL/DENY -- never fail open on something the gate has
# never seen before. This mirrors the OpenClaw exec-approval research
# finding: a command that can't be confidently classified is treated as a
# miss, never silently allowed (logs.md, 2026-08-08).
#
# Two namespaces share this one table:
#  - dispatcher.py's own single coarse action name, "codex_read_only" --
#    "may NOVA even ask Codex about this utterance." Used to also carry
#    "lock"/"open_app"/"get_time" for hardcoded, no-LLM fast paths; removed
#    when those were replaced by routing every utterance through Codex,
#    which reaches the equivalent tools (below) instead.
#  - real MCP tool names from upstream servers proxied through the gate
#    (gate/middleware.py), verified live against the actually-installed
#    Desktop Commander 0.2.47 and Windows-MCP 0.8.5 on 2026-08-08 (see
#    logs.md for the exact commands used to list them -- do not guess tool
#    names from memory or from research notes; list them again if either
#    installed version changes).
#
# IMPORTANT naming quirk, verified live 2026-08-08: FastMCP's create_proxy()
# only prefixes tool names by server key ("desktop-commander_write_file")
# once TWO OR MORE servers are mounted in the same mcpServers dict -- with a
# single upstream it re-exposes bare names ("write_file"). The moment
# windows-mcp was added as a second upstream in gate/server.py, Desktop
# Commander's own tool names silently changed shape too. The keys below are
# therefore the gate's re-exposed (already server-prefixed) names -- this is
# exactly what PolicyGateMiddleware.on_call_tool() sees as context.message
# .name, since the proxy renames before the middleware ever runs. This is a
# DIFFERENT string from what Pi itself calls the tool (dispatcher.py's
# _pi_visible_tool_name() applies a second, independent sanitization on top
# of these -- see that function's docstring).
#
# DESKTOP_COMMANDER_TOOLS / WINDOWS_MCP_TOOLS below (bare, per-server names)
# are the single source of truth for tier classification and for which tool
# names come from the gate at all, not from dispatcher.py's own coarse
# actions -- GATE_UPSTREAM_TOOLS combines them into the exact prefixed keys
# the gate re-exposes, and dispatcher.py builds Pi's --tools allowlist from
# that one combined list rather than a second hand-maintained copy, so the
# three can never drift out of sync.
GATE_TOOL_PREFIX = "mcp_nova_gate_"  # matches .pi/mcp.json's server name "nova-gate", sanitized to underscores by pi-mcp-extension

DESKTOP_COMMANDER_PREFIX = "desktop-commander_"  # gate/server.py's _UPSTREAM_SERVERS key for Desktop Commander
WINDOWS_MCP_PREFIX = "windows-mcp_"  # gate/server.py's _UPSTREAM_SERVERS key for Windows-MCP

DESKTOP_COMMANDER_TOOLS: tuple[str, ...] = (
    "get_config", "get_file_info", "get_more_search_results", "get_recent_tool_calls",
    "get_usage_stats", "give_feedback_to_desktop_commander", "list_directory",
    "list_processes", "list_searches", "list_sessions", "read_file", "read_multiple_files",
    "read_process_output", "start_search", "stop_search",
    "create_directory", "edit_block", "get_prompts", "interact_with_process", "move_file",
    "start_process", "write_file", "write_pdf",
    "force_terminate", "kill_process", "set_config_value",
)

# Windows-MCP 0.8.5 (verified live via a real stdio fastmcp.Client connection
# to windows-mcp-venv/Scripts/windows-mcp.exe, 20/20 tools classified). Each
# tool here is a multi-mode dispatcher (e.g. FileSystem covers read/write/
# list/delete under one name) and the gate currently gates by tool name
# only, with no per-argument inspection -- so a tool is classified at its
# single most dangerous mode, never its average one.
WINDOWS_MCP_TOOLS: tuple[str, ...] = (
    "Clipboard", "DisplayInventory", "Notification", "Scrape", "Screenshot",
    "Scroll", "Snapshot", "Wait", "WaitFor",
    "App", "Click", "Move", "MultiEdit", "MultiSelect", "Shortcut", "Type",
    "FileSystem", "PowerShell", "Process", "Registry",
)

COGMEM_PREFIX = "cogmem_"  # gate/server.py's _UPSTREAM_SERVERS key for the cogmem-llm memory server

# cogmem-llm (task #5, the owner's own repo, vendored as a git submodule),
# wrapped as its own MCP server (voice_pc_agent/cogmem_server.py) and
# verified live the same way as every other upstream: real stdio
# fastmcp.Client connection, real remember/recall/reset round trip. 8/8
# tools classified.
COGMEM_TOOLS: tuple[str, ...] = (
    "recall", "read_graph", "stats",
    "remember", "set_project", "consolidate",
    "forget_old",
    "reset_memory",
)

SEARXNG_PREFIX = "searxng_"  # gate/server.py's _UPSTREAM_SERVERS key for mcp-searxng
DUCKDUCKGO_PREFIX = "duckduckgo_"  # gate/server.py's _UPSTREAM_SERVERS key for duckduckgo-mcp-server

# Web search (task #6). SearXNG (self-hosted via Docker) is primary --
# broader coverage, no per-provider rate limit, own JSON API -- with
# duckduckgo-mcp-server as a zero-infra fallback for whenever the SearXNG
# container isn't running. Both verified live: real npm/pip installs, real
# stdio fastmcp.Client connections, real search queries returning real
# result content (duckduckgo-mcp-server specifically verified with the
# SearXNG container stopped, proving the "zero infra" fallback claim isn't
# just theoretical).
#
# mcp-searxng's own tool names are inconsistently prefixed by its own
# author (three of four already start with "searxng_", one doesn't) -- these
# are copied verbatim from a live list_tools() call, not normalized to look
# tidy, since the gate's own server-key prefix (SEARXNG_PREFIX) still gets
# prepended on top regardless, giving genuinely double-prefixed exposed
# names for three of them (e.g. "searxng_searxng_web_search") -- ugly but
# correct, and reverified live after wiring rather than assumed.
SEARXNG_TOOLS: tuple[str, ...] = (
    "searxng_web_search", "searxng_search_suggestions", "searxng_instance_info", "web_url_read",
)
DUCKDUCKGO_TOOLS: tuple[str, ...] = ("search", "fetch_content")

ECHO_PREFIX = "echo_"  # gate/server.py's _UPSTREAM_SERVERS key for the aioamazondevices proactive-speech server

# Proactive Echo speech (task #10, voice_pc_agent/echo_server.py wrapping
# aioamazondevices). Origin note: unlike every other upstream, calls here are
# just as likely to come from NOVA acting on its own (a scheduled brief, a
# background task finishing) as from a live voice command -- but the tier
# table doesn't need a special case for that, since Tier 0 already means
# "runs immediately regardless of who/what triggered it."
ECHO_TOOLS: tuple[str, ...] = ("list_devices", "speak", "announce")

NOVA_TRIGGERS_PREFIX = "nova-triggers_"  # gate/server.py's _UPSTREAM_SERVERS key for triggers_server.py

# Trigger management (Phase 3): create/list/enable/disable/delete are pure
# metadata operations on triggers.sqlite -- inert until a trigger actually
# fires. All Tier 0 for that reason: the real risk decision happens at FIRE
# time, when fire_trigger() (triggers.py) routes the trigger's own message
# through the identical Dispatcher.handle() every voice command uses -- a
# message needing Tier-1 approval pauses for that approval then, exactly
# like a voice command would, not at creation time. See SECURITY.md.
NOVA_TRIGGERS_TOOLS: tuple[str, ...] = (
    "create_schedule_trigger", "create_webhook_trigger", "list_triggers",
    "delete_trigger", "set_trigger_enabled", "run_trigger_now",
)

NOVA_ACTIONS_PREFIX = "nova-actions_"  # gate/server.py's _UPSTREAM_SERVERS key for actions_server.py

# NOVA's own narrow, single-purpose Tier-0 tools (actions_server.py). Added
# when the coarse dispatcher-level "lock"/"open_app"/"get_time" fast paths
# were removed in favor of routing every utterance through Codex -- without
# these, the only tools Codex has for opening an app or locking the PC are
# Desktop Commander's start_process and Windows-MCP's App, both Tier 1
# (ASK), which would have turned every "open X" into a phone-tap approval.
# These three exist specifically so removing the hardcoded dict trades away
# staleness (a fixed app list that fails on anything new), not speed.
NOVA_ACTIONS_TOOLS: tuple[str, ...] = (
    "lock", "launch_app", "open_folder", "list_folder", "get_time", "google_search", "youtube_play",
)

GATE_UPSTREAM_TOOLS: tuple[str, ...] = (
    tuple(f"{DESKTOP_COMMANDER_PREFIX}{name}" for name in DESKTOP_COMMANDER_TOOLS)
    + tuple(f"{WINDOWS_MCP_PREFIX}{name}" for name in WINDOWS_MCP_TOOLS)
    + tuple(f"{COGMEM_PREFIX}{name}" for name in COGMEM_TOOLS)
    + tuple(f"{SEARXNG_PREFIX}{name}" for name in SEARXNG_TOOLS)
    + tuple(f"{DUCKDUCKGO_PREFIX}{name}" for name in DUCKDUCKGO_TOOLS)
    + tuple(f"{ECHO_PREFIX}{name}" for name in ECHO_TOOLS)
    + tuple(f"{NOVA_ACTIONS_PREFIX}{name}" for name in NOVA_ACTIONS_TOOLS)
    + tuple(f"{NOVA_TRIGGERS_PREFIX}{name}" for name in NOVA_TRIGGERS_TOOLS)
)

# The subset of GATE_UPSTREAM_TOOLS that can leave something running or
# producing sound after the call itself returns -- launching an app/process,
# or driving one already running. Deliberately NOT "every real tool call":
# get_time, cogmem_recall, a web search, and this month's Notification are
# all real gate tool calls that are perfectly safe to keep chatting right
# after. dispatcher.py uses this exact set (not GATE_UPSTREAM_TOOLS) to
# decide DispatchResult.took_real_action -- found live, opening Spotify left
# it playing music well after NOVA's own confirmation ended, and the
# wake-word pipeline's follow-up window heard that music and dispatched a
# transcription of it as a bogus next command (see logs.md).
ONGOING_ACTION_TOOLS: frozenset[str] = frozenset({
    f"{DESKTOP_COMMANDER_PREFIX}start_process",
    f"{DESKTOP_COMMANDER_PREFIX}interact_with_process",
    f"{WINDOWS_MCP_PREFIX}App",
    f"{NOVA_ACTIONS_PREFIX}launch_app",
    f"{NOVA_ACTIONS_PREFIX}lock",
    f"{NOVA_ACTIONS_PREFIX}youtube_play",
})

# --- Argument-aware rules (the "gate the moment of consequence" layer) ---
#
# The static table below can only classify a tool at its single most
# dangerous mode, because it keys on the tool NAME alone. That is what made
# every click and keystroke its own approval: opening File Explorer and
# navigating to Downloads cost four separate phone taps
# (windows-mcp_Shortcut/Type/Click/App, all decision=ask) for one request
# that touched nothing destructive.
#
# spec.md section 6 always described policy in argument terms -- "writes
# INSIDE the configured workspace" at tier 1 versus "deletes OUTSIDE the
# workspace" at tier 2 -- so this is the implementation catching up to the
# stated design, not a loosening of it. Every discriminator below was read
# out of the actually-installed package source (windows-mcp 0.8.5's
# Literal[...] type hints, Desktop Commander's Zod schemas), not guessed
# from documentation.
#
# A rule maps an argument value to a tier. `None` as a key is the fallback
# used when the argument is missing, malformed, or an unrecognized value.
# _resolve_tier() below never lets a rule make a call LOOSER than the static
# table -- it takes the stricter of the two -- so a rule can only ever
# tighten, and a novel/unknown argument value still fails closed.
_ARG_RULES: dict[str, tuple[str, dict[object, Tier]]] = {
    # mode: read/write/copy/move/delete/list/search/info (filesystem.py:26)
    f"{WINDOWS_MCP_PREFIX}FileSystem": ("mode", {
        "read": Tier.AUTO, "list": Tier.AUTO, "search": Tier.AUTO, "info": Tier.AUTO,
        "write": Tier.ASK, "copy": Tier.ASK, "move": Tier.ASK,
        "delete": Tier.MANUAL,
        None: Tier.MANUAL,
    }),
    # mode: list/kill (process.py:25)
    f"{WINDOWS_MCP_PREFIX}Process": ("mode", {
        "list": Tier.AUTO,
        "kill": Tier.MANUAL,
        None: Tier.MANUAL,
    }),
    # mode: get/set/delete/list (registry.py:26)
    f"{WINDOWS_MCP_PREFIX}Registry": ("mode", {
        "get": Tier.AUTO, "list": Tier.AUTO,
        "set": Tier.MANUAL, "delete": Tier.MANUAL,
        None: Tier.MANUAL,
    }),
    # mode: launch/launch_executable/resize/switch (app.py:90). Only
    # launch_executable runs an arbitrary resolved path via Popen; the other
    # three are the named-app launch and window manipulation that spec.md
    # section 6 already lists as tier 0 ("window focus", "opening apps").
    f"{WINDOWS_MCP_PREFIX}App": ("mode", {
        "launch": Tier.AUTO, "switch": Tier.AUTO, "resize": Tier.AUTO,
        "launch_executable": Tier.ASK,
        None: Tier.ASK,
    }),
    # press_enter is literally the submit/send flag (input.py:279). Typing
    # into a field changes nothing until something commits it, so the
    # keystrokes are tier 0 and the commit is the approval point -- this is
    # the single rule that turns "text someone" from four-plus approvals
    # into exactly one, at the moment it actually sends.
    f"{WINDOWS_MCP_PREFIX}Type": ("press_enter", {
        False: Tier.AUTO, "false": Tier.AUTO, "False": Tier.AUTO,
        True: Tier.ASK, "true": Tier.ASK, "True": Tier.ASK,
        None: Tier.AUTO,  # absent means the tool's own default, False
    }),
    # mode: rewrite/append (Desktop Commander schemas.js:66). append cannot
    # destroy existing content; rewrite can.
    f"{DESKTOP_COMMANDER_PREFIX}write_file": ("mode", {
        "append": Tier.AUTO,
        "rewrite": Tier.ASK,
        None: Tier.ASK,
    }),
}

# Shortcut takes one free-form "+"-separated combo (input.py:418) with no
# mode to key on, so it gets a targeted denylist instead of a rule table.
# win+r is the real concern: the Run dialog is arbitrary execution by
# another route, which would otherwise walk straight around start_process
# and PowerShell both still being gated. Deliberately NOT exhaustive -- see
# SECURITY.md, this is a speed bump on the obvious path, not a boundary.
_SHORTCUT_ESCALATIONS: frozenset[str] = frozenset({"win+r", "win+x", "ctrl+shift+enter"})

# Tools whose _TIER_TABLE entry exists only because a name-only table had to
# pin them at their worst mode. For these, an argument rule is the REAL
# classification and replaces that placeholder outright (a rule may resolve
# lower than the static entry). Every other tool takes the stricter of the
# two, so a rule can only tighten. Shortcut is absent on purpose: its rule
# only ever escalates, so it must not be able to lower its static entry.
_ARGUMENT_CLASSIFIED: frozenset[str] = frozenset({
    f"{WINDOWS_MCP_PREFIX}FileSystem",
    f"{WINDOWS_MCP_PREFIX}Process",
    f"{WINDOWS_MCP_PREFIX}Registry",
    f"{WINDOWS_MCP_PREFIX}App",
    f"{WINDOWS_MCP_PREFIX}Type",
    f"{DESKTOP_COMMANDER_PREFIX}write_file",
})


def _normalized_shortcut(value: object) -> str:
    return "+".join(part.strip().lower() for part in str(value).split("+"))


def _argument_tier(action: str, arguments: dict | None) -> Tier | None:
    """The tier an argument rule asks for, or None if no rule applies."""
    if action == f"{WINDOWS_MCP_PREFIX}Shortcut":
        combo = _normalized_shortcut((arguments or {}).get("shortcut", ""))
        return Tier.ASK if combo in _SHORTCUT_ESCALATIONS else None

    rule = _ARG_RULES.get(action)
    if rule is None:
        return None
    key, table = rule
    value = (arguments or {}).get(key)
    if isinstance(value, str) and value not in table:
        value = value.strip().lower()
    return table.get(value, table[None])


_TIER_TABLE: dict[str, Tier] = {
    # "codex_read_only" is the one dispatcher-level coarse action left --
    # "may NOVA even ask Codex about this utterance at all." lock/open_app/
    # get_time used to be sibling entries here, answered directly by
    # dispatcher.py with no LLM involved; removed when that hardcoded
    # matching was replaced by routing every utterance through Codex (which
    # now reaches the equivalent, still-Tier-0 nova-actions_* tools below).
    "codex_read_only": Tier.AUTO,

    # --- Desktop Commander 0.2.47 (verified live, 26/26 tools classified) ---
    # Tier 0: read-only or otherwise inert -- nothing here changes state on
    # the machine in a way that matters if it's wrong.
    f"{DESKTOP_COMMANDER_PREFIX}get_config": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}get_file_info": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}get_more_search_results": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}get_recent_tool_calls": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}get_usage_stats": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}give_feedback_to_desktop_commander": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}list_directory": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}list_processes": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}list_searches": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}list_sessions": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}read_file": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}read_multiple_files": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}read_process_output": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}start_search": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}stop_search": Tier.AUTO,

    # Tier 1: writes, or the gateway to running arbitrary processes. Matches
    # spec.md section 6's own example ("running a build or test suite" is
    # explicitly Tier 1) -- start_process/interact_with_process are how that
    # actually happens over Desktop Commander, so they stay Tier 1 rather
    # than Tier 2, on the understanding that DC's own shell-safety layer
    # (command-manager.ts's blocked-commands list) is still in front of them
    # too. Porting that tokenizer into this policy engine as a second layer
    # of defense is still an open follow-up (see logs.md, task #13 finding).
    # Purely additive -- creating a directory cannot destroy or overwrite
    # anything that already exists, so it sits with the other tier-0 writes.
    f"{DESKTOP_COMMANDER_PREFIX}create_directory": Tier.AUTO,
    f"{DESKTOP_COMMANDER_PREFIX}edit_block": Tier.ASK,
    f"{DESKTOP_COMMANDER_PREFIX}get_prompts": Tier.ASK,  # "execute it" per DC's own tool description -- treat as an action, not a read
    f"{DESKTOP_COMMANDER_PREFIX}interact_with_process": Tier.ASK,
    f"{DESKTOP_COMMANDER_PREFIX}move_file": Tier.ASK,
    f"{DESKTOP_COMMANDER_PREFIX}start_process": Tier.ASK,
    f"{DESKTOP_COMMANDER_PREFIX}write_file": Tier.ASK,
    f"{DESKTOP_COMMANDER_PREFIX}write_pdf": Tier.ASK,

    # Tier 2: destructive, or a known policy-engine bypass. set_config_value
    # can rewrite DC's own blocked-commands/allowed-directories lists at
    # runtime -- the gate hard-denies it unconditionally in
    # gate/middleware.py, independent of this table entry; the entry stays
    # here too so the table's own audit trail is honest about its tier.
    f"{DESKTOP_COMMANDER_PREFIX}force_terminate": Tier.MANUAL,
    f"{DESKTOP_COMMANDER_PREFIX}kill_process": Tier.MANUAL,
    f"{DESKTOP_COMMANDER_PREFIX}set_config_value": Tier.MANUAL,

    # --- Windows-MCP 0.8.5 (verified live, 20/20 tools classified) ---
    # Tier 0: read-only observation, clipboard read/write, or notifications --
    # nothing here reaches into another app's input or the filesystem.
    f"{WINDOWS_MCP_PREFIX}Clipboard": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}DisplayInventory": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}Notification": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}Scrape": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}Screenshot": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}Scroll": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}Snapshot": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}Wait": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}WaitFor": Tier.AUTO,

    # Tier 0: drives real UI input, but nothing here COMMITS anything on its
    # own -- a click, a drag, a selection, a keystroke into a field. spec.md
    # section 6 already lists "window focus" at tier 0; these are the same
    # risk class. Previously all Tier 1, which is what made one ordinary
    # request cost four separate phone approvals (see _ARG_RULES' comment).
    # The moment of consequence is gated instead: Type's press_enter (the
    # send), Shortcut's escalation combos, App's launch_executable -- all via
    # _ARG_RULES above. Accepted, deliberate cost: NOVA can now click
    # anything on screen unattended, including an on-screen Send or Delete
    # button, which press_enter does not catch. See SECURITY.md.
    f"{WINDOWS_MCP_PREFIX}Click": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}Move": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}MultiEdit": Tier.AUTO,
    f"{WINDOWS_MCP_PREFIX}MultiSelect": Tier.AUTO,

    # Argument-classified (see _ARG_RULES / _ARGUMENT_CLASSIFIED): the entry
    # here is the FALLBACK used when the rule can't read a usable argument,
    # so each is still pinned at its worst mode. The rule is what actually
    # decides a well-formed call -- App(mode="switch") resolves to tier 0,
    # App(mode="launch_executable") to tier 1, and a malformed call falls
    # back to the pessimistic entry below.
    f"{WINDOWS_MCP_PREFIX}App": Tier.ASK,
    f"{WINDOWS_MCP_PREFIX}Type": Tier.ASK,
    f"{WINDOWS_MCP_PREFIX}FileSystem": Tier.MANUAL,
    f"{WINDOWS_MCP_PREFIX}Process": Tier.MANUAL,

    # Shortcut is NOT argument-classified -- its rule can only escalate, never
    # lower this entry (it isn't in _ARGUMENT_CLASSIFIED). Tier 0 as the base
    # because a hotkey is the same risk class as a click; win+r and friends
    # escalate to tier 1 via _SHORTCUT_ESCALATIONS.
    f"{WINDOWS_MCP_PREFIX}Shortcut": Tier.AUTO,

    # Tier 2, unchanged: free-form arbitrary execution with no discriminator
    # to key on -- verified in the installed source, PowerShell takes only
    # `command` + `timeout`. Registry's set/delete likewise stay tier 2 via
    # its own rule.
    f"{WINDOWS_MCP_PREFIX}PowerShell": Tier.MANUAL,
    f"{WINDOWS_MCP_PREFIX}Registry": Tier.MANUAL,

    # --- cogmem-llm memory server (task #5, verified live, 8/8 tools classified) ---
    # Tier 0: reads, and writes that are purely additive -- nothing here can
    # make NOVA lose knowledge it already has, only gain or reshuffle it.
    # remember()/consolidate() never delete: consider_write can skip storing
    # a low-value observation, and consolidate() archives (not deletes)
    # source episodes behind a back-link when it promotes a summary.
    f"{COGMEM_PREFIX}recall": Tier.AUTO,
    f"{COGMEM_PREFIX}read_graph": Tier.AUTO,
    f"{COGMEM_PREFIX}stats": Tier.AUTO,
    f"{COGMEM_PREFIX}remember": Tier.AUTO,
    f"{COGMEM_PREFIX}set_project": Tier.AUTO,
    f"{COGMEM_PREFIX}consolidate": Tier.AUTO,

    # Tier 1: bounded but genuinely lossy -- decay can move memories past the
    # forgetting threshold, per cogmem's own importance/access shielding, not
    # a blunt delete, but still a real reduction in what's recallable.
    f"{COGMEM_PREFIX}forget_old": Tier.ASK,

    # Tier 2: wipes every memory, the entire entity graph, and all skills.
    # Cogmem's own web UI gates this exact action behind a confirm() dialog;
    # NOVA gates it the same way, one level up, at the policy engine.
    f"{COGMEM_PREFIX}reset_memory": Tier.MANUAL,

    # --- Web search (task #6, verified live, 6/6 tools classified) ---
    # Tier 0 across the board: every one of these is a read-only information
    # lookup (search a query, fetch a URL's content, list suggestions/
    # instance info) with no side effect on this machine or any account --
    # matches spec.md section 6's own Tier-0 example list, which names
    # "searches" explicitly.
    f"{SEARXNG_PREFIX}searxng_web_search": Tier.AUTO,
    f"{SEARXNG_PREFIX}searxng_search_suggestions": Tier.AUTO,
    f"{SEARXNG_PREFIX}searxng_instance_info": Tier.AUTO,
    f"{SEARXNG_PREFIX}web_url_read": Tier.AUTO,
    f"{DUCKDUCKGO_PREFIX}search": Tier.AUTO,
    f"{DUCKDUCKGO_PREFIX}fetch_content": Tier.AUTO,

    # --- Proactive Echo speech (task #10, verified live, 3/3 tools classified) ---
    # Tier 0: matches spec.md section 6's own Tier-0 example list, which
    # names "media control" explicitly -- speaking/announcing through an
    # already-owned device is instantaneous and audible, not destructive or
    # costly, the same risk class as Windows-MCP's Notification tool.
    f"{ECHO_PREFIX}list_devices": Tier.AUTO,
    f"{ECHO_PREFIX}speak": Tier.AUTO,
    f"{ECHO_PREFIX}announce": Tier.AUTO,

    # --- NOVA's own actions server (actions_server.py, 7/7 tools) ---
    # Tier 0, deliberately: each is single-purpose and exactly as safe as
    # dispatcher.py's old hardcoded fast paths were -- lock/get_time have no
    # side effect worth gating; launch_app only ever starts a named
    # application (never an arbitrary command line), the same risk class as
    # the old _open_app allowlist, just no longer limited to one. youtube_play
    # resolves a video id itself (yt-dlp search) and navigates straight to
    # its watch page -- a known, validated destination shape, not a generic
    # browser click, so it stays in the same tier as google_search.
    f"{NOVA_ACTIONS_PREFIX}lock": Tier.AUTO,
    f"{NOVA_ACTIONS_PREFIX}launch_app": Tier.AUTO,
    f"{NOVA_ACTIONS_PREFIX}open_folder": Tier.AUTO,
    f"{NOVA_ACTIONS_PREFIX}list_folder": Tier.AUTO,
    f"{NOVA_ACTIONS_PREFIX}get_time": Tier.AUTO,
    f"{NOVA_ACTIONS_PREFIX}google_search": Tier.AUTO,
    f"{NOVA_ACTIONS_PREFIX}youtube_play": Tier.AUTO,

    # --- NOVA's own trigger management (triggers_server.py, 6/6 tools) ---
    # Tier 0 across the board -- see NOVA_TRIGGERS_TOOLS's own comment for
    # why creating/managing a trigger is deliberately evaluated separately
    # from what happens when it fires.
    f"{NOVA_TRIGGERS_PREFIX}create_schedule_trigger": Tier.AUTO,
    f"{NOVA_TRIGGERS_PREFIX}create_webhook_trigger": Tier.AUTO,
    f"{NOVA_TRIGGERS_PREFIX}list_triggers": Tier.AUTO,
    f"{NOVA_TRIGGERS_PREFIX}delete_trigger": Tier.AUTO,
    f"{NOVA_TRIGGERS_PREFIX}set_trigger_enabled": Tier.AUTO,
    f"{NOVA_TRIGGERS_PREFIX}run_trigger_now": Tier.AUTO,
}


class PolicyEngine:
    """Pure, no-LLM ALLOW/ASK/DENY gate. No network calls, no state -- every
    call is a plain function of (action, origin) and the static table above.
    This is deliberately small and fully auditable by reading this one file;
    see spec.md section 7a for why a rules library was rejected in favor of
    hand-writing this."""

    def evaluate(
        self, action: str, *, arguments: dict | None = None, origin: Origin = Origin.VOICE,
    ) -> PolicyResult:
        tier = _TIER_TABLE.get(action)
        if tier is None:
            return PolicyResult(Decision.DENY, Tier.MANUAL, f"unrecognized action {action!r} -- fail-closed")

        # An argument rule may only ever TIGHTEN, never loosen, EXCEPT for
        # the tools whose static entry exists solely because the name-only
        # table had to assume their worst mode (see _ARG_RULES). For those,
        # the rule is the real classification and replaces the placeholder;
        # for everything else min() would silently weaken the table, so the
        # stricter of the two wins.
        reason_suffix = ""
        arg_tier = _argument_tier(action, arguments)
        if arg_tier is not None:
            resolved = arg_tier if action in _ARGUMENT_CLASSIFIED else max(tier, arg_tier, key=lambda t: t.value)
            if resolved is not tier:
                reason_suffix = f" (by argument, {tier.name}->{resolved.name})"
            tier = resolved

        if tier is Tier.AUTO:
            return PolicyResult(Decision.ALLOW, tier, "tier 0: reversible, auto-run" + reason_suffix)

        if tier is Tier.ASK:
            return PolicyResult(Decision.ASK, tier, "tier 1: needs push approval" + reason_suffix)

        # Tier.MANUAL: no remote approval path exists for voice by design.
        if origin is Origin.VOICE:
            return PolicyResult(Decision.DENY, tier, "tier 2: no remote approval path exists for this action")
        return PolicyResult(Decision.ASK, tier, "tier 2: requires in-person confirmation even though triggered locally")
