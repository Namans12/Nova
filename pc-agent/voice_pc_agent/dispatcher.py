from __future__ import annotations

import asyncio
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .approvals import ApprovalManager
from .actions_server import get_time, launch_app, lock, open_folder
from .audit import AuditLog
from .command_recipes import CommandRecipeStore, is_cacheable_recipe
from .policy import (
    COGMEM_PREFIX,
    DUCKDUCKGO_PREFIX,
    ECHO_PREFIX,
    GATE_TOOL_PREFIX,
    GATE_UPSTREAM_TOOLS,
    NOVA_ACTIONS_PREFIX,
    ONGOING_ACTION_TOOLS,
    Decision,
    PolicyEngine,
    SEARXNG_PREFIX,
)

_PI_MAX_TOOL_NAME_LEN = 64

# Local Qwen is deliberately not given the coding/file/process tool surface.
# It can handle quick desktop actions, current-information search, and NOVA
# memory; repository work remains an explicit Codex request. Every tool here
# still passes through the same MCP policy gate.
_LOCAL_TOOL_NAMES = frozenset({
    f"{NOVA_ACTIONS_PREFIX}launch_app",
    f"{NOVA_ACTIONS_PREFIX}open_folder",
    f"{NOVA_ACTIONS_PREFIX}get_time",
    f"{COGMEM_PREFIX}recall",
    f"{COGMEM_PREFIX}remember",
    f"{COGMEM_PREFIX}stats",
    f"{COGMEM_PREFIX}read_graph",
    f"{SEARXNG_PREFIX}searxng_web_search",
    f"{SEARXNG_PREFIX}searxng_search_suggestions",
    f"{SEARXNG_PREFIX}searxng_instance_info",
    f"{SEARXNG_PREFIX}web_url_read",
    f"{DUCKDUCKGO_PREFIX}search",
    f"{DUCKDUCKGO_PREFIX}fetch_content",
})

# Ollama's Windows server defaults to a 4k context on this machine. Keep the
# local turn's live tool schema comfortably below that ceiling; the broader
# allowlist above remains the policy boundary for future context-sized local
# models. Coding, file-writing, process, PowerShell, and browser-automation
# tools are not in either set.
_LOCAL_RUNTIME_TOOL_NAMES = frozenset({
    f"{NOVA_ACTIONS_PREFIX}launch_app",
    f"{NOVA_ACTIONS_PREFIX}open_folder",
    f"{NOVA_ACTIONS_PREFIX}get_time",
    f"{COGMEM_PREFIX}recall",
    f"{COGMEM_PREFIX}remember",
    f"{SEARXNG_PREFIX}searxng_web_search",
    f"{SEARXNG_PREFIX}web_url_read",
})


def _pi_visible_tool_name(gate_internal_name: str) -> str:
    """The name Pi actually sees for a gate tool, e.g.
    "desktop-commander_write_file" -> "mcp_nova_gate_desktop_commander_write_file".

    This is a SEPARATE sanitization step from the gate's own server-prefixing
    (policy.py's GATE_UPSTREAM_TOOLS) -- pi-mcp-extension wraps
    "<GATE_TOOL_PREFIX minus trailing _><gate_internal_name>" and then
    replaces every non-alphanumeric character (including the hyphens in
    "desktop-commander"/"windows-mcp") with "_", truncating to 64 chars with
    a hash suffix on collision. Reimplemented verbatim from the real
    installed .pi/npm/node_modules/pi-mcp-extension/src/tool-bridge.ts's
    buildToolName(), verified 2026-08-08 -- one tool
    ("desktop-commander_give_feedback_to_desktop_commander") is long enough
    to actually hit the truncation path, so this can't be skipped in favor
    of a plain string-replace.
    """
    raw = f"{GATE_TOOL_PREFIX}{gate_internal_name}"
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", raw)
    if len(safe) <= _PI_MAX_TOOL_NAME_LEN:
        return safe
    tool_hash = _to_base36(abs(_java_string_hashcode(safe)))[:8]
    return safe[: _PI_MAX_TOOL_NAME_LEN - 9] + "_" + tool_hash


def _java_string_hashcode(value: str) -> int:
    """Reimplements buildToolName()'s `(acc << 5) - acc + charCode | 0`
    reduction (a standard Java-style string hash) with JS's 32-bit signed
    integer wraparound (the `| 0` in the original)."""
    acc = 0
    for char in value:
        acc = (acc << 5) - acc + ord(char)
        acc &= 0xFFFFFFFF
        if acc >= 0x80000000:
            acc -= 0x100000000
    return acc


def _to_base36(number: int) -> str:
    if number == 0:
        return "0"
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = []
    while number:
        number, rem = divmod(number, 36)
        out.append(digits[rem])
    return "".join(reversed(out))


@dataclass(frozen=True)
class DispatchResult:
    spoken: str
    category: str
    # True if this turn actually invoked a real upstream gate tool (opening
    # an app, launching a process, etc.) rather than just answering with
    # text. Distinguishes "tell me a joke" from "open Spotify and play X" --
    # both are category="codex_read_only", but only the second can leave
    # something audibly running on the PC (Spotify itself) after NOVA's own
    # spoken confirmation ends. The local wake-word pipeline (wakeword.py)
    # uses this to decide whether it's safe to open a blind follow-up
    # listening window, or whether the wake word should be required again --
    # found live: an unrelated "Noah?" got transcribed and dispatched as a
    # bogus follow-up turn because Spotify kept playing music through the
    # PC's own speakers well after the confirmation ended.
    took_real_action: bool = False


class Dispatcher:
    """Route every utterance to Codex/Pi, which reaches real actions only
    through the gate's tools.

    A very small set of unambiguous, Tier-0 phrases (open Chrome/Spotify,
    open a known folder, lock the PC, and tell the time) is handled directly
    by the same narrow implementations in actions_server.py. This avoids
    starting a fresh Pi process for the commonest local actions. The matcher
    is deliberately bounded: arbitrary app names, shell commands, and every
    ambiguous phrase still go through Codex/Pi and the normal gate. Explicit
    "ask Codex ..." requests always bypass these fast paths.

    Every action -- even today's harmless ones -- passes through the same
    policy gate (task #7) that will later stand between voice and real
    device control (task #11). Tier 0 actions clear it instantly and always
    have; wiring them through now proves the gate, the audit log, and the
    approval transport work end-to-end on real traffic before anything that
    can actually cause harm is ever routed through the same path.
    """

    def __init__(
        self,
        workspace: Path,
        enable_pi_agent: bool,
        *,
        policy: PolicyEngine,
        audit: AuditLog,
        approvals: ApprovalManager,
        enable_gate: bool = False,
        approval_timeout_sec: float = 120.0,
        pi_provider: str = "openai-codex",
        pi_model: str = "",
        enable_local_model: bool = False,
        local_model_provider: str = "ollama",
        local_model: str = "qwen3:4b-instruct",
        enable_codex_echo_tools: bool = False,
        recipe_store: CommandRecipeStore | None = None,
    ) -> None:
        self.workspace = workspace
        self.enable_pi_agent = enable_pi_agent
        self.policy = policy
        self.audit = audit
        self.approvals = approvals
        self.enable_gate = enable_gate
        self.approval_timeout_sec = approval_timeout_sec
        # Which model Pi actually calls -- see PI_PROVIDER/PI_MODEL in
        # .env.example. pi_model empty means "let the provider pick its own
        # default" (no --model flag at all), same as before this was
        # configurable.
        self.pi_provider = pi_provider
        self.pi_model = pi_model
        self.enable_local_model = enable_local_model
        self.local_model_provider = local_model_provider
        self.local_model = local_model
        # Whether Codex may call the Echo speech tools itself. Off by
        # default: its text answer is ALREADY spoken by whichever voice owns
        # the channel (local_voice.py), so a self-initiated echo_announce
        # put the same answer on a second device -- confirmed happening in
        # the real audit log. Turn on only to get explicit "announce X on
        # the Echo" requests working again.
        self.enable_codex_echo_tools = enable_codex_echo_tools
        self.recipe_store = recipe_store

    async def handle(
        self,
        utterance: str,
        history: list[dict] | None = None,
        location: dict[str, str] | None = None,
    ) -> DispatchResult:
        # An utterance with an explicit "(ask) codex (to) ..." prefix is
        # unwrapped to its request text; anything else -- literally every
        # utterance now, since dispatcher.py no longer answers anything
        # itself -- reaches the same read-only agent, unwrapped. This is the
        # general agentic fallback (task #4): the wake phrase no longer
        # needs to be "codex" specifically, and Codex, not a regex here,
        # decides intent for every request that reaches this method.
        explicit_codex_prompt = self._codex_prompt(utterance)
        is_explicit_codex_request = explicit_codex_prompt is not None
        agent_prompt = explicit_codex_prompt if is_explicit_codex_request else utterance
        use_local_model = self.enable_local_model and not is_explicit_codex_request

        if not self.enable_pi_agent:
            if is_explicit_codex_request:
                return DispatchResult("Codex requests are disabled on this computer.", "codex_disabled")
            return DispatchResult("That command is not in the approved voice allowlist.", "rejected")

        # Keep the latency-sensitive, low-risk desktop intents off the fresh
        # Pi/MCP startup path. This is an optimization only for exact,
        # bounded phrases; the policy/audit decision is still made immediately
        # before the action, and all other utterances use the normal agent.
        if not is_explicit_codex_request and self.enable_gate:
            fast = await self._try_fast_action(utterance)
            if fast is not None:
                return fast
            if self.recipe_store is not None and location is None:
                recipe = await self.recipe_store.lookup(utterance)
                if recipe is not None:
                    replay = await self._run_nova_action(
                        utterance, recipe.action, recipe.arguments, category="cached_action",
                    )
                    if replay.category == "cached_action":
                        await self.recipe_store.touch(recipe.key)
                        return replay
                    await self.recipe_store.delete(recipe.key)

        gated = await self._gate("codex_read_only", utterance, f"Ask Codex: {agent_prompt[:120]}")
        if gated is not None:
            return gated
        # Snapshot the latest audit row id before asking Codex so we can
        # tell afterward whether it actually invoked a real upstream gate
        # tool (PolicyGateMiddleware logs every one to this SAME AuditLog
        # instance, in-process) versus just answering with text. See
        # DispatchResult.took_real_action for why that distinction matters.
        before = await self.audit.recent(limit=1)
        watermark = before[0].id if before else 0
        if location:
            spoken = await self._ask_pi(
                agent_prompt,
                history=history,
                location=location,
                provider=self.local_model_provider if use_local_model else self.pi_provider,
                model=self.local_model if use_local_model else self.pi_model,
                local_mode=use_local_model,
            )
        else:
            # Keep the old call shape when no location is available so local
            # wake-word, trigger, and existing test callers remain unchanged.
            spoken = await self._ask_pi(
                agent_prompt,
                history=history,
                provider=self.local_model_provider if use_local_model else self.pi_provider,
                model=self.local_model if use_local_model else self.pi_model,
                local_mode=use_local_model,
            )
        after = await self.audit.recent(limit=20)
        # ONGOING_ACTION_TOOLS, not the full GATE_UPSTREAM_TOOLS -- a plain
        # get_time/cogmem_recall/web-search call is a real gate tool too, but
        # it's finished the instant it returns, safe to keep chatting right
        # after. Only launching/driving an app or process can leave
        # something running that the follow-up window could mistake for a
        # new command.
        took_real_action = any(
            row.id > watermark and row.action in ONGOING_ACTION_TOOLS for row in after
        )
        if self.recipe_store is not None and not is_explicit_codex_request and location is None:
            await self._learn_recipe(utterance, watermark, after)
        return DispatchResult(spoken, "codex_read_only", took_real_action=took_real_action)

    @staticmethod
    def _fast_action_spec(utterance: str) -> tuple[str, str | None] | None:
        """Return (action, argument) only for deliberately narrow phrases."""
        text = re.sub(r"[.!?]+$", "", utterance.strip(), flags=re.IGNORECASE)
        if not text:
            return None

        app = re.fullmatch(
            r"(?:please\s+)?(?:to\s+)?(?:open|launch|start)\s+(?:the\s+)?"
            r"(chrome|google\s+chrome|spotify|notepad|vs\s+code|visual\s+studio\s+code)",
            text,
            flags=re.IGNORECASE,
        )
        if app:
            return "launch_app", re.sub(r"\s+", " ", app.group(1)).lower()

        folder = re.fullmatch(
            r"(?:please\s+)?(?:open|show|go\s+to|navigate\s+to)\s+(?:the\s+)?"
            r"(downloads|documents|desktop|pictures|music|videos)(?:\s+(?:folder|directory))?",
            text,
            flags=re.IGNORECASE,
        )
        if folder:
            return "open_folder", folder.group(1).lower()

        if re.fullmatch(
            r"(?:please\s+)?(?:lock(?:\s+the)?\s+(?:computer|pc|laptop|workstation)|"
            r"lock\s+(?:computer|pc|laptop|workstation))",
            text,
            flags=re.IGNORECASE,
        ):
            return "lock", None

        if re.fullmatch(
            r"(?:please\s+)?(?:what(?:'s|\s+is)\s+the\s+time|what\s+time\s+is\s+it|"
            r"current\s+time|tell\s+me\s+the\s+time)",
            text,
            flags=re.IGNORECASE,
        ):
            return "get_time", None
        return None

    async def _try_fast_action(self, utterance: str) -> DispatchResult | None:
        spec = self._fast_action_spec(utterance)
        if spec is None:
            return None
        action, argument = spec
        arguments = (
            {"name": argument} if action == "launch_app" else
            {"path": argument} if action == "open_folder" else
            {}
        )
        return await self._run_nova_action(
            utterance, f"{NOVA_ACTIONS_PREFIX}{action}", arguments,
            category="fast_action", remember=True,
        )

    async def _run_nova_action(
        self,
        utterance: str,
        action_name: str,
        arguments: dict,
        *,
        category: str,
        remember: bool = False,
    ) -> DispatchResult:
        if not is_cacheable_recipe(action_name, arguments):
            return DispatchResult("That action cannot be safely replayed.", "denied")
        policy_result = self.policy.evaluate(action_name, arguments=arguments)
        row_id = await self.audit.record(
            utterance=utterance,
            action=action_name,
            tier=policy_result.tier.value,
            decision=policy_result.decision.value,
            reason=policy_result.reason,
        )
        if policy_result.decision is Decision.DENY:
            await self.audit.resolve(row_id, "denied")
            return DispatchResult("That action is not allowed from voice.", "denied")
        if policy_result.decision is Decision.ASK:
            if not self.approvals.configured:
                await self.audit.resolve(row_id, "denied_no_approval_transport")
                return DispatchResult("That needs approval, but approvals aren't set up yet.", "denied")
            outcome = await self.approvals.request(f"NOVA fast action: {utterance[:120]}")
            if not outcome.approved:
                await self.audit.resolve(row_id, f"not_approved:{outcome.reason}")
                return DispatchResult("Approval was denied or timed out.", "denied")

        try:
            action = action_name.removeprefix(NOVA_ACTIONS_PREFIX)
            if action == "launch_app":
                await asyncio.to_thread(launch_app, arguments["name"])
                spoken = f"Opened {arguments['name']} .".replace(" .", ".")
                took_real_action = True
            elif action == "open_folder":
                await asyncio.to_thread(open_folder, arguments["path"])
                spoken = f"Opened the {arguments['path']} folder."
                took_real_action = True
            elif action == "lock":
                await asyncio.to_thread(lock)
                spoken = "Computer locked."
                took_real_action = True
            else:
                data = await asyncio.to_thread(get_time)
                spoken = f"The time is {data['spoken']}."
                took_real_action = False
            await self.audit.resolve(row_id, "completed")
            if remember and self.recipe_store is not None:
                await self.recipe_store.save(utterance, action_name, arguments)
            return DispatchResult(spoken, category, took_real_action=took_real_action)
        except Exception:
            # Keep implementation/path details out of speech while retaining
            # a useful failure state in the audit trail.
            await self.audit.resolve(row_id, "failed")
            action = action_name.removeprefix(NOVA_ACTIONS_PREFIX)
            if action == "launch_app":
                spoken = f"I couldn't open {arguments['name']}."
            elif action == "open_folder":
                spoken = f"I couldn't open the {arguments['path']} folder."
            elif action == "lock":
                spoken = "I couldn't lock the computer."
            else:
                spoken = "I couldn't read the time."
            return DispatchResult(spoken, f"{category}_error")

    async def _learn_recipe(self, utterance: str, watermark: int, rows: list) -> None:
        """Remember one successful narrow action selected by the LLM."""
        if self.recipe_store is None:
            return
        for row in rows:
            if row.id <= watermark or row.outcome != "completed":
                continue
            marker = f"{row.action}("
            if not row.utterance.startswith(marker) or not row.utterance.endswith(")"):
                continue
            try:
                arguments = json.loads(row.utterance[len(marker):-1])
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if is_cacheable_recipe(row.action, arguments):
                await self.recipe_store.save(utterance, row.action, arguments)
                return

    async def _gate(self, action: str, utterance: str, detail: str) -> DispatchResult | None:
        """Evaluate `action` against the policy engine and log the decision.
        Returns a DispatchResult to short-circuit with on deny/timeout, or
        None if the caller should proceed. See policy.py for the tier
        definitions and spec.md section 6/7 for the reasoning."""
        result = self.policy.evaluate(action)
        row_id = await self.audit.record(
            utterance=utterance, action=action, tier=result.tier.value,
            decision=result.decision.value, reason=result.reason,
        )

        if result.decision is Decision.ALLOW:
            await self.audit.resolve(row_id, "allowed")
            return None

        if result.decision is Decision.DENY:
            await self.audit.resolve(row_id, "denied")
            return DispatchResult("That action is not allowed from voice.", "denied")

        # Decision.ASK
        if not self.approvals.configured:
            await self.audit.resolve(row_id, "denied_no_approval_transport")
            return DispatchResult("That needs approval, but approvals aren't set up yet.", "denied")

        outcome = await self.approvals.request(detail)
        await self.audit.resolve(row_id, "approved" if outcome.approved else f"not_approved:{outcome.reason}")
        if not outcome.approved:
            return DispatchResult("Approval was denied or timed out.", "denied")
        return None

    @staticmethod
    def _codex_prompt(utterance: str) -> str | None:
        match = re.match(r"^\s*(?:ask\s+)?codex\s+(?:to\s+)?(.+?)\s*$", utterance, flags=re.IGNORECASE)
        return match.group(1) if match else None

    async def _ask_pi(
        self,
        request: str,
        *,
        history: list[dict] | None = None,
        location: dict[str, str] | None = None,
        provider: str | None = None,
        model: str | None = None,
        local_mode: bool = False,
    ) -> str:
        if self.enable_gate:
            # Real device control (task #11): Pi's own built-in bash/write/
            # edit stay OUT of --tools below on purpose -- those bypass the
            # gate entirely, since they're Pi's own direct filesystem/shell
            # access, not MCP calls. Only read/grep/find/ls (Pi's built-ins,
            # already safe) plus the mcp_nova_gate_* tools (every one of
            # which passes through PolicyGateMiddleware -- gate/middleware.py
            # -- before it can touch anything) are enabled. --approve trusts
            # the project-local .pi/settings.json and .pi/mcp.json that
            # register the extension and point it at the gate; without it
            # the extension doesn't load at all and no gate tools appear,
            # verified directly on 2026-08-08 (see logs.md).
            offered = GATE_UPSTREAM_TOOLS
            if local_mode:
                offered = tuple(
                    name for name in offered
                    if name in _LOCAL_TOOL_NAMES and name in _LOCAL_RUNTIME_TOOL_NAMES
                )
            if not self.enable_codex_echo_tools:
                offered = tuple(name for name in offered if not name.startswith(ECHO_PREFIX))
            gate_tools = ",".join(_pi_visible_tool_name(name) for name in offered)
            policy = (
                "You are responding to a spoken request. Work only in the supplied workspace. "
                "Use your read/grep/find/ls tools or the mcp_nova_gate_* tools to actually "
                "complete the request -- reading, writing, editing, and running processes are "
                "all available through the gate tools and will pause for a human's approval "
                "when needed; proceed normally rather than declining upfront. "
                "IMPORTANT: some gate tools run instantly (reads, searches, memory, notifications) "
                "and some pause for a human to approve on their phone, which can take up to two "
                "minutes or fail entirely if they're away from it -- prefer the instant tools "
                "whenever they can answer the request. Four requests have their own dedicated, "
                "instant, no-approval tools: checking the current time (get_time), locking this "
                "PC (lock), opening any application by name (launch_app, works for any "
                "installed app -- never guess at a path or shell out to launch one), and opening "
                "a folder in File Explorer (open_folder, takes Downloads/Documents/Desktop/"
                "Pictures/Music/Videos or any real path). Use those directly instead of reaching "
                "for a general shell command, process launch, or UI-automation tool (clicking, "
                "typing) -- those always need a separate approval for every single click or "
                "keystroke, which is slower and needs several approvals for something this "
                "well-defined. For "
                "other general knowledge or live information (weather, news, facts), use a "
                "web-search tool instead of running a shell command to look it up, since search "
                "never needs approval and a process launch always does. Only reach for an "
                "approval-requiring tool when the task genuinely requires taking an action none "
                "of the above covers (writing a file, running a build, clicking something), not "
                "just answering a question or opening something by name. "
                "Never read or reveal secrets, credentials, .env files, or tokens. "
                "Your answer below is ALREADY read aloud to the user automatically, on whichever "
                "device they spoke to -- never try to speak or announce it yourself through a "
                "tool, or they hear the same thing twice on two devices. "
                "Give a concise, spoken-friendly answer under 90 words describing what you did "
                "and its actual result. "
            )
            if local_mode:
                policy += (
                    "You are the local NOVA assistant. Do not perform coding, repository, file-editing, "
                    "process, PowerShell, browser-automation, or credential tasks. If the request needs "
                    "those capabilities, tell the user to say 'ask Codex to ...'. "
                )
            policy += "Request: "
            if local_mode:
                # Keep the local model on the explicitly allowlisted NOVA/MCP surface.
                extra_args = ["--approve", "--tools", gate_tools]
            else:
                extra_args = ["--approve", "--tools", f"read,grep,find,ls,{gate_tools}"]
            # A tier-1 call inside this Pi run may sit waiting on a human's
            # approval tap for up to approval_timeout_sec; Pi's own process
            # must be allowed to outlive that wait with real margin, or it
            # gets killed mid-approval and the tap arrives too late to matter.
            timeout = max(75.0, self.approval_timeout_sec + 30.0)
        else:
            policy = (
                "You are responding to a spoken request. Work only in the supplied workspace. "
                "You are read-only: inspect files if needed, but do not propose commands to execute. "
                "Never read or reveal secrets, credentials, .env files, or tokens. "
                "Give a concise, spoken-friendly answer under 90 words. Request: "
            )
            extra_args = ["--no-extensions", "--tools", "read,grep,find,ls"]
            timeout = 75.0

        # asyncio.create_subprocess_exec on Windows calls CreateProcess
        # directly and does NOT do the shell's PATHEXT extension search --
        # "pi" here is actually an npm-installed pi.CMD shim, and passing
        # the bare name raises FileNotFoundError even though `pi` works
        # fine from an interactive shell. shutil.which() does the same
        # PATH+PATHEXT resolution a shell would and hands back the real,
        # extensioned path CreateProcess can actually launch. Found by the
        # task #11 integration test (see logs.md, 2026-08-08) -- this was a
        # latent bug in the pre-existing codex_read_only path too, not
        # something introduced by task #11; it had just never been
        # exercised against the real `pi` binary from this code before.
        pi_executable = shutil.which("pi")
        if pi_executable is None:
            return "Codex is unavailable. The pi command was not found on PATH."

        # Task #5: the Worker's DO attaches recent turns (task #5's other
        # half -- worker/src/index.ts's `turns` table) to every command
        # envelope, since the PC agent process itself is stateless across
        # reconnects/restarts. --no-session already means Pi starts each
        # call with a blank slate; this is what gives Codex short-term
        # continuity instead, without needing Pi's own session state at all.
        prompt = policy + request
        if location:
            country = location.get("countryCode", "").strip()
            postal = location.get("postalCode", "").strip()
            if country and postal:
                prompt += (
                    "\n\nTrusted Alexa device location context for this request only: "
                    f"country/region={country}, postal code={postal}. "
                    "Use this context only for weather or other location-aware information; "
                    "do not expose or remember it."
                )
        if history:
            lines = [
                f'- You said "{turn.get("utterance", "")}" and I said "{turn.get("spoken", "") or "(no reply recorded)"}"'
                for turn in history
                if turn.get("utterance")
            ]
            # Found live: putting this BEFORE the actual request made the
            # model treat the whole prompt as a chat transcript to
            # continue rather than a task to complete -- it would answer
            # with a bare "How can I help with the project?" and ignore
            # the real request entirely, reproduced directly against the
            # real model (not guessed from the symptom). Moving history
            # AFTER the request, explicitly labeled as background only, and
            # explicitly naming the exact failure mode to avoid, fixed it
            # in the same reproduction. Two compounding changes made this
            # much more likely to hit in practice than when task #5 first
            # wrote this: conversation mode (this session) means history
            # is non-empty on almost every follow-up turn, and removing
            # the deterministic fast paths (also this session) means every
            # utterance, not just ones that needed Codex before, now goes
            # through this exact code path.
            if lines:
                prompt = (
                    prompt
                    + "\n\n(Background only, already handled -- do not repeat or re-execute "
                    + "any of this, and do not just greet or ask what to work on. Fully answer "
                    + "the request above using this only as context, if it's relevant at all.) "
                    + "Recent conversation, oldest first:\n" + "\n".join(lines)
                )

        # Pi's --model accepts a bare model ID ("gpt-5.5") or a self-
        # contained "provider/id" form ("anthropic/claude-sonnet-5") -- when
        # PI_MODEL uses the latter, it already fully determines the
        # provider, so --provider is omitted rather than passed alongside a
        # value that could disagree with it (Pi's own docs don't say which
        # one would win, and there's no reason to rely on that being
        # resolved in whichever order this project happens to guess).
        selected_model = model if model is not None else self.pi_model
        selected_provider = provider if provider is not None else self.pi_provider
        model_args = ["--model", selected_model] if selected_model else []
        provider_args = [] if "/" in selected_model else ["--provider", selected_provider]
        process = await asyncio.create_subprocess_exec(
            pi_executable,
            *provider_args,
            *model_args,
            "--no-session",
            "--no-context-files",
            "--no-skills",
            "--no-prompt-templates",
            *extra_args,
            "--thinking", "low",
            "--print",
            prompt,
            cwd=self.workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            process.kill()
            await process.communicate()
            return "Codex did not finish in time."
        if process.returncode != 0:
            return "Codex is unavailable. Check the Pi login on the computer."
        answer = " ".join(stdout.decode("utf-8", errors="replace").split())
        return answer[:600] if answer else "Codex returned no response."
