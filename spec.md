# NOVA — Neural Operations Voice Assistant

**Status:** living document. Last updated: see top of `logs.md`.
**Read this before touching code. Read `logs.md` after this, newest entries at the bottom.**

## 1. Vision (in the owner's words, kept verbatim so intent doesn't drift)

> Something like Jarvis that controls my PC and runs Claude/Codex for me and does
> proper extensive searches and talks to me. I can speak and it can do anything
> at any time.

Concretely, that decomposes into five capabilities, none optional:

1. **Voice in** — Amazon Echo (2nd Gen) today; a local wake-word pipeline on the PC later, because the Echo platform cannot hold an open conversation (see §3).
2. **Real reasoning** — not regex matching. An LLM (Codex/Pi now, Claude integrated later) that plans and uses tools.
3. **Full device control** — Windows-MCP + Desktop Commander wired into the reasoning loop, gated by confirmation for anything destructive.
4. **Persistent memory / interconnectivity** — the assistant remembers across commands, sessions, and days. "Everything" connected — DO storage (hot session state) and `cogmem-llm` (durable knowledge/skills), integrated together, not siloed.
5. **Reliable, no migrations** — prefer boring, durable choices over clever ones that require future rework. This is an explicit, standing constraint on every decision below, not just an aspiration.

## 2. Current architecture (as of this document, verified against source)

```
Echo (2nd Gen)
   |  speech
   v
Alexa Custom Skill  (private, Development stage, invocation "nova assistant")
   |  HTTPS POST /alexa  (Alexa-signed request)
   v
Cloudflare Worker  (voice-codex-relay.namanshrimal12.workers.dev)
   - worker/src/index.ts: verifyAlexaRequest() checks Signature-256/Signature,
     SignatureCertChainUrl (must be s3.amazonaws.com/echo.api/*), certificate
     CN=echo-api.amazon.com, timestamp within 150s, and applicationId ==
     ALEXA_SKILL_ID secret. No AWS Lambda in this path — verification happens
     directly in the Worker.
   - Replies "On it." immediately (shouldEndSession varies), fire-and-forget.
   v
CommandBroker (Durable Object, SQLite-backed: new_sqlite_classes)
   - Holds one live WebSocket to the PC agent (`pcSocket`, hibernation-safe
     via ctx.getWebSockets()[0] fallback).
   - POST /command -> relays JSON envelope down the socket -> 202/503.
   - SQLite storage is PROVISIONED BUT UNUSED (this.ctx.storage never called).
   v  wss://.../connect  (Bearer PC_TOKEN, outbound-only from the PC)
PC Agent  (pc-agent/voice_pc_agent, Python 3.11, runs as a per-user
           scheduled task via install-nova-task.ps1 -> start-nova.ps1)
   - __main__.py: reconnect loop, exponential backoff.
   - dispatcher.py: Dispatcher.handle() — STILL a linear regex/dict chain:
       1. "lock (the) pc/computer/workstation" -> ctypes LockWorkStation
       2. "open <chrome|vs code|spotify>" -> os.startfile (fixed alias map)
       3. "(ask) codex (to) ..." -> _ask_pi(): Pi CLI, --provider openai-codex,
          --tools read,grep,find,ls (READ-ONLY, no memory, no MCP, one-shot)
       4. anything else -> hardcoded rejection string
   - speaker.py: MiniSpeaker.say() -> edge-tts (primary) with SAPI fallback
     (pc-agent/sapi_tts.ps1, fully offline) -> serves file over a LAN HTTP
     server -> casts to the Google Home Mini via pychromecast.
   v
Google Home Mini — speaks the result.
```

**What this is right now:** a proven, working, but architecturally "dumb" remote
control. No LLM tool-use loop, no MCP, no persistent memory, no web search.
That gap between "proven pipe" and "Jarvis" is exactly what the roadmap below
closes.

## 3. Platform constraints (researched, not assumed — treat as physical law, not a bug list)

These came out of a full read of the Alexa Skills Kit docs plus 2026-current
material. They are hard platform ceilings; do not design around wishful
alternatives to them.

| Constraint | Detail |
|---|---|
| **8-second Lambda/Worker response deadline** | Alexa enforces this itself. NOVA must never block on real work synchronously — ack fast, work async. Already correctly implemented. |
| **No spontaneous speech from the Echo** | Proactive Events / Notifications API only chimes + lights the ring; the user must ask "what did I miss?" Reminders require an in-session token to create and only ever speak fixed boilerplate. **Neither can make the Echo talk unprompted.** |
| **The one thing that *can* make it talk unprompted: a Routine** | Officially-gated path (Custom Triggers for Routines) needs a certified skill + an Amazon developer-preview request. **Self-serve workaround (recipe below, task #10):** expose one virtual device via a minimal Smart Home skill; PC backend sends a `ChangeReport` when it wants to speak; one user-configured Routine ("device on -> run NOVA skill") pulls dynamic content from the backend and speaks it via the skill's own Lambda-equivalent response. |
| **Session window is ~8s per turn, extendable once via reprompt** | `shouldEndSession:false` lets a user chain 2-3 quick turns without re-saying the invocation name, but there is no indefinite/open channel. Not a substitute for real conversation. |
| **Voice ID (`context.System.person.personId`)** | Available, no account linking needed. **Wired in — task #16, done 2026-08-09.** `worker/src/voice-id.ts`, gated behind `OWNER_PERSON_ID` (unset by default). Still needs Alexa's household "Recognize My Voice" feature enabled before `personId` is ever populated on a real request — an owner-side step, not yet done. |
| **Private/Development-stage skills never expire, need no certification** | Beta Testing's 90-day clock does not apply — NOVA should stay in Development stage forever. |
| **Scheduled Routines can invoke the skill natively** | "Trigger = Schedule, Action = Run skill" works today, no special access. Good enough for "every morning at 7, brief me." |
| **Alexa+ / MCP builder toolkit** | Brand-gated preview (Bosch, iRobot, Lyft, etc.), no individual self-serve path, no published integration schema. Not usable today — revisit periodically, do not build against it. |
| **Echo 2nd Gen hardware** | Matter controller (yes, via OTA). Thread border router (no — needs 4th-gen+). Excluded from Alexa+ generative features permanently. Voice-only, no APL/screen. |

**Conclusion baked into the roadmap:** the Echo is, and will remain, a
**trigger + occasional notifier**, never a standing conversational channel.
Real Jarvis-style back-and-forth requires the local wake-word pipeline
(future work, not yet a numbered task — add one when we get there).

## 4. Decisions log (dated; append, never silently rewrite — see logs.md for the narrative version)

- **2026-08-08 — Lambda adapter: DELETE, not "keep as documented fallback."** The
  Worker now verifies Alexa's signature directly (`worker/src/index.ts`); the
  Lambda path is fully dead. Owner's own words: wants something that "stays
  intact with future changes rather than migrations." A second, unused ingress
  path is exactly the kind of thing that rots and confuses a future agent —
  delete it outright.
- **2026-08-08 — Executor order: Codex (Pi) first, Claude integrated last.**
  Codex/Pi is already working end-to-end with a live ChatGPT subscription
  login. Don't disturb a working path to chase a theoretical improvement;
  add Claude as a second executor option once Codex's agentic loop (task #4)
  is proven, not before.
- **2026-08-08 — Memory: dual-layer, integrated, not siloed.** Owner wants
  "both, with integrated connectivity." Durable Object SQLite storage
  (already provisioned, currently unused) is the fast/hot session-state
  layer (last command, pending confirmations, in-flight task state).
  `cogmem-llm` (wrapped as an MCP server — see task #5) is the durable,
  cross-session knowledge/skill layer (Voyager-style skill reuse,
  project scoping, entity graph). They are not redundant: DO storage answers
  "what just happened in this session," cogmem answers "what do I know, and
  have I done this before."
- **2026-08-08 — Full device control means Windows-MCP + Desktop Commander,
  wired in behind the confirmation gate, not skipped.** Owner explicitly
  confirmed this over skipping the gate. Task #7 (gate) must land, in code,
  before task #11 (actual wiring) — this is a hard ordering constraint, not
  a suggestion.
- **2026-08-08 — TTS: edge-tts stays primary (voice quality), but must fail
  fast and never silently succeed empty.** Reliability doesn't have to mean
  "always use the worse-sounding offline voice" — it means the flaky path
  can't hang or lie about succeeding. See task #9's exact fix.
- **2026-08-08 — Gate tool names are server-prefixed by FastMCP once a
  second upstream is mounted, and this is NOT a config choice — it's
  `create_proxy()`'s default behavior the moment `mcpServers` has ≥2 entries.**
  Verified live: with only Desktop Commander mounted (task #11), the gate
  re-exposed bare names (`write_file`); the moment Windows-MCP was added as a
  second upstream (task #15), Desktop Commander's own names silently became
  `desktop-commander_write_file` too. `policy.py`'s tier table, `gate/
  middleware.py`'s hard-deny set, and `dispatcher.py`'s Pi `--tools`
  allowlist all had to move to these server-prefixed keys. Any *third*
  upstream added later inherits this automatically — no code change needed
  beyond adding its own tier-table entries under its own prefix. Pi then
  applies ITS OWN independent sanitization on top (hyphens to underscores,
  64-char truncation with a hash suffix) — `dispatcher.py`'s
  `_pi_visible_tool_name()` reimplements `pi-mcp-extension`'s real
  `buildToolName()` byte-for-byte (verified against the actual installed
  package, not the docs) rather than hand-picking sanitized strings, so a
  future long tool name from any upstream can't silently drift out of sync
  with what Pi is actually given.
- **2026-08-08 — Task #10: bypass the AWS Lambda + Smart Home skill + manual
  Routine plan entirely, in favor of `aioamazondevices` as the PRIMARY path,
  not the fallback.** Owner's own words: "Find any other alternate to bypass
  this!!" after being told the originally-planned path needs a new AWS
  Lambda, a new Login-with-Amazon OAuth client, and the owner manually
  creating a Routine in the Alexa app — none of which this codebase can do
  on the owner's behalf (no AWS console access, and account-linking/Routine
  creation happen in consoles/apps outside this session's reach regardless).
  `aioamazondevices` needs none of that: direct Speak/Announce against the
  owner's own Amazon account. Confirmed the account is amazon.com/US before
  committing, since the library has one open, unresolved bug
  (chemelli74/aioamazondevices#1011) that would have broken login entirely
  for a non-`.com` marketplace account. The original design stays documented
  as the fallback (§5c), not deleted — if Amazon's own auth ever breaks this
  lighter path, the official-surfaces route is still there to fall back to.
- **2026-08-08 — A one-time interactive credential step must be a
  standalone, owner-run script — never something this codebase executes on
  the owner's behalf.** `register_echo.py` prompts for the owner's Amazon
  email/password/OTP directly in their own terminal; no agent working on
  this codebase ever sees or handles that password, confirmed by reading
  `aioamazondevices`' own source to prove the runtime path NOVA's gate
  actually uses (`login_mode_stored_data()`) never touches it, only the
  session tokens that one-time run produces. This is the same pattern this
  project already used for `NTFY_TOPIC`/`APPROVAL_TOKEN` (task #7) and for
  Docker/AWS-console-gated setup steps generally — the codebase writes the
  automation, the owner performs the one step that needs their own
  credentials.

## 5. Task roadmap (mirrors the live TaskList tool — that is the source of truth for status; this table is for humans/agents without tool access)

| # | Task | Depends on | Why this order |
|---|---|---|---|
| 1 | Fix skill.json NOVA rename mismatch | — | Trivial, independent, do anytime |
| 2 | Enable Worker observability | — | Trivial, independent, needed before debugging anything bigger |
| 3 | Fix scheduled-task log redirection | — | Trivial, independent, needed to trust "is it running" |
| 8 | Delete the dormant Lambda adapter | — | Trivial, independent, reduces confusion before bigger changes land |
| 9 | Harden TTS fallback (fail fast, no silent empty success) | — | Trivial, independent |
| 12 | Research agent-framework alternatives (OpenClaw etc.) | — | Informs task #4's design; run in parallel with the above |
| **4** ✅ | **Build the agentic fallback (Codex + tool loop) in `dispatcher.py`** | 12 (informs, doesn't block) | **Done 2026-08-08.** Widened to any unmatched utterance (not just "codex ..."), scoped to `read,grep,find,ls` only, and now routes through #7's gate. `dispatcher.py` `handle()`. |
| **7** ✅ | **Build the confirmation + audit-log gate** | 4 | **Done 2026-08-08.** `policy.py` (tiers), `audit.py` (SQLite log), `approvals.py` (ntfy transport) + Worker `/approve` relay. Verified with a real POST to ntfy.sh — see logs.md. Populating tier 1/2 with real tool names is task #11's job, not this one's. |
| **11** ✅ | **Wire Desktop Commander into the executor, behind the gate** | 4, 7 | **Done 2026-08-08.** This is what "full control of my device" actually means. `pc-agent/voice_pc_agent/gate/` (FastMCP proxy + `PolicyGateMiddleware`), Pi connected via `pi-mcp-extension`. Verified with a real Pi round-trip through the real gate to the real Desktop Commander — see logs.md for the exact commands and the one real bug it caught. |
| **15** ✅ | **Add Windows-MCP as a second upstream on the gate** | 11 | **Done 2026-08-08.** Installed Python 3.14 + `windows-mcp` 0.8.5 in its own venv (`pc-agent/windows-mcp-venv`), added as a second `mcpServers` entry in `gate/server.py`. Discovered live that mounting a second upstream makes FastMCP prefix every tool name by server (`desktop-commander_write_file`, `windows-mcp_App`) — moved `policy.py`, `gate/middleware.py`, and `dispatcher.py`'s Pi allowlist to these prefixed names, and reimplemented Pi's own further name-sanitization (`_pi_visible_tool_name()`) rather than hand-picking strings. All 20 Windows-MCP tools classified and verified: 9 Tier-0, 7 Tier-1, 4 Tier-2. Verified with a real two-upstream gate (all tiers incl. hard-deny and tier-2 immediate-deny) and a real Pi round-trip that actually read the live clipboard through gate → Windows-MCP — see logs.md. |
| **5** ✅ | **Wire up persistent memory (DO storage + cogmem-llm, integrated)** | 4 | **Done 2026-08-08.** cogmem-llm vendored as a git submodule (`pc-agent/cogmem-llm`), wrapped as a third gate upstream (`voice_pc_agent/cogmem_server.py`, 8 tools). Bypasses cogmem's own LLM-backed `chat()`/`handle()` on purpose -- only the memory read/write primitives are exposed, since Pi/Codex already does the reasoning; cogmem's own backend (used only for importance scoring + entity extraction) auto-falls-back to its deterministic offline stub with zero API keys configured, so no new external dependency was introduced. DO half: `worker/src/index.ts`'s `CommandBroker` now has a real `turns` SQLite table, attaches the last 6 turns to every command envelope, and gained a `webSocketMessage` handler so the PC agent can report each result back -- gives Codex short-term continuity across a PC agent process that's otherwise stateless across restarts. Verified with a real three-upstream gate (all tiers) and a real `wrangler dev` round trip proving history actually persists and attaches correctly. |
| **6** ✅ | **Add web search** | 4 | **Done 2026-08-08.** SearXNG (self-hosted, `searxng/docker-compose.yml`) as primary + `duckduckgo-mcp-server` as zero-infra fallback, both wired as gate upstreams (6 tools total, all Tier 0). Verified live: real SearXNG container running with its JSON API enabled (the exact `search.formats` gotcha this doc already flagged), real `mcp-searxng`/`duckduckgo-mcp-server` installs, real search queries returning real results through the full gate + policy path -- duckduckgo specifically re-verified with the SearXNG container stopped, proving the fallback claim for real. |
| **10** ✅ | **Proactive Echo notifications** | — | **Done 2026-08-08, via a lighter path than originally planned.** The owner asked to bypass the AWS Lambda + Smart Home skill + manual Alexa-app Routine requirement entirely; research confirmed `aioamazondevices` (already in this doc's §5c bill-of-materials as an alternative) needs none of that -- direct Speak/Announce against the owner's own Amazon account via a one-time interactive OTP login. Wired as a sixth gate upstream (`voice_pc_agent/echo_server.py`, 3 tools, all Tier 0). The registration step (`pc-agent/register_echo.py`) is a standalone script the owner runs themselves, interactively, in their own terminal -- confirmed by reading the library's own source that its password is never read again after that one run, only the resulting session tokens are. Confirmed with the owner their account is amazon.com/US, sidestepping this library's one open, unresolved bug (marketplace-domain hardcoding, GitHub issue #1011) -- though the real registration later showed the account is actually amazon.in; the library self-corrected the domain post-login regardless (logs.md has the full correction). The original virtual-device + Routine design stays documented as the fallback if this account-based path ever breaks, per this doc's own bill-of-materials row for it. |
| **16** ✅ | **Voice ID gating (`personId`)** | 4, 7, 11 | **Done 2026-08-09.** `worker/src/voice-id.ts`'s `isOwnerAuthorized()` -- pure, zero-dependency, fail-closed (a missing personId denies, same as an unrecognized action anywhere else in this project) -- gates `RunCommandIntent`/`CodexIntent` specifically, never the inert built-ins (Help/Cancel/Stop/Fallback). Off by default via `OWNER_PERSON_ID`; unset, behavior is unchanged from before this task. `personId` is always logged (visible via `wrangler tail`) so the owner can read their own value off a real request rather than needing a separate diagnostic endpoint. Split into its own module specifically so the policy predicate is unit-testable without needing to forge Alexa's real request signature just to exercise one conditional -- verified with a real test against the exported function (5/5 cases: gating off allows anything, matching/mismatched/missing personId with gating on). Requires Alexa's own household "Recognize My Voice" voice-profile feature to be enabled first, or `personId` is never present and every command gets denied the moment this is turned on -- an owner-side setup step, not yet done. |
| **17** ✅ | **Local wake-word pipeline** | 4 | **Fully done 2026-08-09.** See section 5c-2 for the full build (mic → wake-word → VAD → local STT → the same `Dispatcher`) and the real bug found and fixed along the way. Off by default via `ENABLE_LOCAL_WAKE_WORD`. The owner trained the real "Nova" model via the `alfiedennen/openwakeword-colab-2026` Colab fork (the official notebook is confirmed broken, see 5c-2) and dropped `nova.onnx` at the configured path. Live end-to-end verification with the owner actually speaking: the real trained wake word fired correctly, twice, each time correctly VAD-endpointed, transcribed, and dispatched through the real `Dispatcher` with a real audit row (`codex_read_only`/`allow`/`allowed`) — the one piece no unattended script could verify. |

## 5b. Future work — deferred but real, not just unscheduled

- **Claude as a second executor.** The vision (§1) names "Codex/Pi now, Claude integrated later"; the decisions log's 2026-08-08 entry confirmed this order explicitly. Codex/Pi's agentic loop (task #4) has been proven and extended six times since (tasks #5/#6/#10/#11/#15/#16); Claude was never started. The gate architecture (§5c) was built specifically so this is a second executor pointed at the same gate, not a second policy system -- most of the work already exists.

## 5c-2. Task #17: local wake-word pipeline — built AND fully verified 2026-08-09

`voice_pc_agent/wakeword.py`: mic (`sounddevice`) → wake-word detection
(`openwakeword`, ONNX inference framework -- Windows has no `tflite-runtime`
wheel) → VAD-endpointed recording (`pysilero-vad`) → local STT
(`faster-whisper`, `base.en`/CPU/int8 -- verified sub-second latency on this
machine) → the SAME `Dispatcher.handle()` every Alexa command already goes
through. Off by default via `ENABLE_LOCAL_WAKE_WORD`.

**The custom "Nova" wake word could not be trained on this Windows machine
directly** -- confirmed live: `piper-phonemize` (a dependency of the
official automated training notebook) has no Windows wheels at all, and the
notebook's own text says training is Linux-only for exactly this reason;
GitHub confirms the official notebook has been broken since Nov 2025 (issue
#296) with a fix issue still open as of April 2026 (#326), unresolved. The
owner trained "Nova" on Google Colab instead, using the community fork
`alfiedennen/openwakeword-colab-2026` (`train_wakeword.ipynb`) rather than
the official notebook -- free-tier T4 GPU, ~75-90 min. The resulting
`nova.onnx` was dropped at `pc-agent/wakeword-models/nova.onnx`; no code
change was needed for `resolve_wakeword_model()` to pick it up and stop
falling back to the bundled `hey_jarvis` placeholder.

**Live end-to-end verification, with the owner actually speaking**: ran the
real `LocalWakeWordPipeline` against the real trained model for a bounded
45-second window (run in the background specifically so the "say Nova now"
instruction and the live listening window overlapped in real time, after an
first attempt that ran synchronously and closed before the owner ever saw
the prompt). The real wake word fired twice, each time correctly
VAD-endpointed, transcribed, and dispatched through the real `Dispatcher`,
each producing a real audit row (`codex_read_only`/`allow`/`allowed`) --
this is the one piece no unattended script could have verified.

**A real bug found and fixed during verification**: `asyncio.wait_for(asyncio.to_thread(queue.get), timeout=...)`
does not actually stop the underlying blocking call when the asyncio side
times out -- the worker thread keeps blocking on `queue.get()` forever,
permanently leaking one thread from the default executor pool per timeout.
A first real test (feeding recorded audio through `_listen_and_dispatch()`)
hung for over an hour before this was diagnosed and fixed by using
`queue.Queue.get()`'s own native `timeout` parameter instead. See logs.md
for the full narrative.

**A second real bug, found from the owner's own first complex real-world
request ("Zen Malik on Spotify")**: `run()`'s loop originally `await`ed a
dispatch inline, blocking the mic-draining loop for the dispatch's full
duration -- for a slow Codex call this caused real driver-level "input
overflow" warnings, and let a mid-processing retry spawn a second,
independent Codex/Pi/gate session competing with the first. Fixed with a
single-consumer routing redesign: `run()`'s loop is the only reader of the
mic queue and forwards chunks into a per-dispatch `asyncio.Queue` while a
dispatch (now a separate `asyncio.Task`) is in flight, instead of running
wake-word detection on them. See logs.md's 2026-08-09 "Real architectural
bug" entry for the full narrative, including a design mistake (two
concurrent consumers racing on one queue) caught and fixed before it was
ever tested.

**Conversation mode (added after real use)**: one wake word opens a
conversation, not a single turn -- after each answer the pipeline listens
~6s for a follow-up with no wake word needed, carries the last 6 turns into
each dispatch as history, and ends when the user stops talking. This is the
capability §3 says the Echo platform structurally cannot provide, and it was
the missing piece that made this channel feel like a command line rather
than an assistant. It required `MiniSpeaker.say()` to start returning the
clip duration: `say()` returns when playback *starts*, so without that the
follow-up window opened mid-sentence and the mic heard NOVA's own answer
through the speaker and dispatched it back. See SECURITY.md for the
deliberate wake-word-gate weakening this represents and what still bounds it.

**Speaker latency**: a real production log showed a trivial, LLM-free
command taking 16s, ~13s of which was purely getting audio out (per-response
mDNS discovery, an app quit+relaunch of the app already running, and a
consistently-403ing Edge TTS being retried every time). Fixed via a
persistent Cast connection, a conditional `quit_app()`, and an Edge TTS
circuit breaker: steady-state response went 13s -> 0.93s, measured. The old
per-call path also leaked one TCP connection to the device per response,
confirmed on the running agent.

**Gate connection latency (bigger than the speaker fix)**: the gate
(`gate/server.py`) was passing a raw upstream-server dict to
`create_proxy()`, which reconnects all six upstream MCP servers fresh on
EVERY incoming request -- confirmed at ~55s per request against the real,
live gate, three times in a row with zero warm-up benefit. Since Pi runs
`--no-session` and is a fresh subprocess every command, this was paid on
every single command, not once per restart. Fixed by connecting a
persistent `Client` once at PC-agent startup and holding it open for the
gate's lifetime: 55s -> under 1s per request, measured against a spare
instance of the gate. This is what actually made `UpstreamSessionSerializer`
(§5c-2 above) load-bearing rather than speculative.

**Conversation mode is now action-aware**: a turn that invokes a real
upstream gate tool (`DispatchResult.took_real_action`) ends the conversation
instead of opening a follow-up window -- found live, opening Spotify left it
playing music through the PC's own speakers well after NOVA's confirmation
ended, and the follow-up window transcribed that music and dispatched it as
a bogus command ("Noah?"). Only pure informational turns can lead into a
follow-up now.

**Origin decision**: commands from this channel are still evaluated as
`Origin.VOICE`, not `Origin.LOCAL`, even though the mic is physically
attached to the PC -- anyone in earshot can trigger it, the same threat
model as a person in the room with an Echo. See SECURITY.md.

### 5a. OPEN DECISION — must be resolved before task #4 starts (not yet decided)

Research (task #12, full report in `logs.md` 2026-08-08) surfaced **OpenClaw**
(github.com/openclaw/openclaw) — a real, MIT-licensed, 385k-star personal
assistant project that is architecturally near-identical to NOVA's end goal:
a local daemon ("Gateway"), device companion processes ("Nodes", including a
Windows node with shell/browser/screen/TTS/STT), MCP client *and* server
support, voice wake, and skills/memory. Two independent Alexa bridges into it
already exist and prove the same transport topology NOVA uses.

**The fork:**

- **Option A — adopt OpenClaw as the substrate.** Keep the Cloudflare Worker
  + Alexa skill as a custom "channel" into it; get ~90% of the roadmap
  (device control, memory, skills, MCP) for free under MIT.
- **Option B — stay custom** (the plan as written in this document): a thin
  policy layer (see the executor design below) that wraps Pi/Codex now and
  Claude later, with Windows-MCP/Desktop Commander mounted directly.

**Why this isn't a free win, despite the capability overlap:** OpenClaw has
shipped four CVEs in about two months of its life (CVE-2026-25253/24763/26322/26329,
one CVSS 8.8), was renamed three times in ten weeks (Warelay -> Moltbot ->
OpenClaw) before its creator left to join OpenAI and a foundation took over,
and SecurityScorecard found tens of thousands of vulnerable internet-exposed
instances. Every one of those is an *exposure* bug that doesn't apply to a
loopback-only, single-operator install — but "three names and a maintainer
departure in ten weeks" is close to the literal definition of the migration
risk the owner explicitly said they want to avoid.

**Recommendation on file (not yet approved):** Option B, for exactly that
reason — keep the piece we care about (the voice-origin confirmation tiers,
`cogmem-llm`) under our own control, and treat every framework, including
Pi/Codex itself, as a swappable executor behind one stable policy layer. Full
reasoning, the executor architecture (Layer A executor adapters / Layer B
policy engine / Layer C approval transport), and the six rules for exposing
Windows-MCP + Desktop Commander safely are in `logs.md`'s 2026-08-08 entry —
read that before task #4 begins either way.

**This blocks task #4 starting.** Do not begin the agentic fallback until
this is explicitly decided (record the decision in §4 above when it lands).

**DECIDED 2026-08-08: Option B.** Owner confirmed. Everything below (§5c)
is the concrete build plan for it.

### 5c. Bill of materials — the resolved architecture for Option B

Two full research passes (tasks #12/#13/#14, 8 subagents total, every
citation backed by a `gh api` commit SHA — full detail in `logs.md`) landed
on one clean architectural answer, not just a components list:

> **NOVA's Layer B is its own MCP server** (built with `fastmcp`), acting as
> a **gating proxy** in front of Windows-MCP and Desktop Commander. It holds
> warm client connections to both (via `fastmcp-slim[client]`) and re-exposes
> a filtered, policy-checked tool surface. **Both executors point at this one
> gate, never at the real servers directly** — Pi via `pi-mcp-extension`
> (requires dropping `--no-extensions`, but Pi's MCP config only ever names
> NOVA's gate URL), and the later Claude Agent SDK executor via its own
> `mcp_servers` config pointed at the same gate. This is *why* the executor
> is swappable without duplicating policy logic — the gate is the one thing
> that doesn't change.

| Layer / need | Component | License | Verdict |
|---|---|---|---|
| Layer A — warm MCP subprocess lifecycle | `fastmcp-slim[client]` 3.4.6 + official `mcp` 2.0.0 SDK | Apache-2.0 / MIT | **DEPEND.** `keep_alive` transports + built-in dead-session detection + connection-race locking already do what a hand-rolled ~400-line supervisor would. Do not hand-write this. |
| Layer B — the policy engine itself | — (custom) | — | **WRITE IT YOURSELF**, ~300 lines, zero dependencies. Every OPA/Cedar/Oso/rule-engine option evaluated requires a sidecar, a Rust toolchain, or forces a ternary decision into a binary one. Port two small designs from OpenClaw's TypeScript (read-only, reimplement): the two-axis `(security, ask)` algebra with monotone layer merging, and `!parseable → ASK` fail-closed. |
| Windows OS control | Windows-MCP (`CursorTouch/Windows-MCP`) | MIT | **DEPEND**, spawned as its own stdio subprocess in an isolated **Python ≥3.14** venv (confirmed requirement — not 3.13; confirmed on this machine too, only 3.13/3.10 are installed). No conflict with NOVA's own interpreter since it's a separate process either way. **Installed and wired in as a second gate upstream — task #15, done 2026-08-08.** |
| Terminal/filesystem control | Desktop Commander (`wonderwhy-er/DesktopCommanderMCP`) | MIT | **DEPEND**, npm-spawned subprocess. Its `set_config_value` tool is a policy bypass (model-mutable) — the gate must hard-DENY that tool unconditionally. |
| Shell-command safety logic (feeds the policy engine) | Desktop Commander's `command-manager.ts` `extractCommands`/`extractBaseCommand` | MIT | **REIMPLEMENT in Python.** Highest-value single artifact found across all research — encodes real injection-bypass fixes (`$()` inside quotes, backticks, env-var prefixes, basename stripping) you'd otherwise ship as CVEs. |
| Pi → gate wiring | `pi-mcp-extension` | (Pi is MIT) | **DEPEND**, but requires dropping `--no-extensions` from the existing Pi invocation — point its MCP config only at NOVA's own gate, never at Windows-MCP/Desktop Commander directly. |
| Web search | SearXNG (self-hosted, Docker) + `ihor-sokoliuk/mcp-searxng` | AGPL-3.0 (service only, no obligation) / MIT | **Installed and wired in as a gate upstream — task #6, done 2026-08-08.** `search.formats: [html, json]` set in `searxng/core-config/settings.yml` per this row's own warning, verified live (no 403s). |
| Web search fallback | `nickclyde/duckduckgo-mcp-server` | MIT | **Installed and wired in as a gate upstream — task #6, done 2026-08-08.** Verified live with the SearXNG container deliberately stopped, proving the zero-infra fallback claim rather than just asserting it. |
| Web search — explicitly rejected | Brave Search API | MIT (code), but— | **SKIP.** Free tier ended Feb 2026; now uncapped metered billing with a card on file. |
| Browser automation (if ever needed) | `microsoft/playwright-mcp` | Apache-2.0 | **DEPEND**, run with `--isolated --blocked-origins <sensitive sites>`. No server-side approval mechanism — the gate must implement the confirmation prompt itself before forwarding any click/type/navigate. |
| Memory (long-term) | `cogmem-llm` (existing) wrapped as an MCP server | — | **Vendored as a git submodule + wrapped as a gate upstream — task #5, done 2026-08-08.** Did NOT copy the official `modelcontextprotocol/servers` `src/memory` tool names as-is: cogmem's real data model (typed memories + graph + skills + maintenance loops) doesn't map cleanly onto that reference server's flat entity/relation API, so tool names were chosen to match what cogmem actually does (`remember`/`recall`/`read_graph`/`consolidate`/`forget_old`/`reset_memory`) rather than forcing a fit for the sake of the naming convention. |
| Memory fallback | Official `server-memory` (flat JSONL) | MIT/Apache-2.0 | **Not implemented this pass.** FastMCP's proxy already isolates a dead/misbehaving upstream subprocess to just that server's tools (verified behavior from the task #14 research) rather than taking the whole gate down, which covers the actual failure mode this row was guarding against. A dedicated JSONL fallback remains a nice-to-have, not a gap, unless that isolation is later found to be less complete than assumed. |
| Memory schema design (for DO SQLite, task #5) | OpenClaw's `memory-schema-base.ts` design (read-only, not published on npm) | MIT (not applicable — nothing to depend on) | **Deliberately NOT ported — done 2026-08-08, differently.** That design (files-as-truth + `(path, source)` identity + hash/mtime dirty-detection) targets a *file-tracking* memory model; NOVA's actual DO-storage need turned out to be much narrower — a rolling window of recent utterance/response turns for short-term conversational continuity, not a general file-change ledger. Built a small purpose-fit `turns` table instead (see task #5's log entry) rather than importing a design built for a different problem. |
| Echo proactive speech | `chemelli74/aioamazondevices` | Apache-2.0 | **Installed and wired in as a gate upstream — task #10, done 2026-08-08, as the PRIMARY path instead of the fallback originally planned here** (owner asked to bypass the AWS Lambda + Smart Home skill + manual Routine requirement in task #10's row below). Requires Python ≥3.12 — no interpreter bump needed, `pc-agent/.venv` was already 3.13.5. Marketplace-domain issue (GitHub issue #1011, confirmed live, still open/unresolved) sidestepped: owner confirmed their account is amazon.com/US, which the library's hardcoded default already assumes correctly. |
| Echo proactive speech, official-surfaces fallback | Virtual smart-home device + Routine (originally task #10) | — | **Stays documented as the fallback, not built.** If the aioamazondevices path above ever breaks (Amazon auth change, the open marketplace bug reappearing for some other reason), this is the one path Amazon's own auth changes can't break, since it uses their own official skill surface — revisit then, not before. |
| Echo proactive speech — explicitly rejected | Voice Monkey, `alexapy`, `alexa-remote-control` | closed-source / degrading | **SKIP.** Voice Monkey's free tier is 200 requests/*month* (NOVA would exhaust it in an afternoon) and closed-source. The scraping-based libraries are actively losing a fight against Amazon's passkey rollout. |
| Approval transport (Layer C) | `ntfy` (self-hosted `ntfy.exe` on the same PC, or ntfy.sh free tier) | Apache-2.0 | **DEPEND.** `http` action buttons POST straight to the Worker; `clear:true` only fires on success, so a failed approval visibly stays on-screen. iOS caveat: buttons work but give no visual confirmation — have the Echo/Mini speak the confirmation too. |
| Ack-fast / async-deliver pattern | `Cormazabal/openclaw-alexa-voice` `proxy.js` three-tier race | MIT | **VENDOR the pattern.** The one rule that matters: on deferral, pass the *already in-flight* promise/task through — never re-issue the query. |
| Speech-text cleanup before TTS | Same repo, `cleanForSpeech`/`truncateForSpeech` | MIT | **VENDOR** — ~10 lines, strips markdown/emoji/URLs/control chars before anything reaches TTS. |
| Multi-turn without carrier phrases | Same repo's `ElicitSlotDirective` re-elicit loop | MIT | **VENDOR** — better than NOVA's current `AMAZON.SearchQuery` carrier-phrase design; re-elicits the slot every turn instead of requiring "ask NOVA to..." each time. |
| Explicitly rejected bridge | `abhinav-TB/openclaw-alexa` | **no license file** | **SKIP entirely** — cannot legally copy, and its `alexacli`-via-prompt-hope mechanism plus hardcoded secrets is an anti-pattern regardless. |
| Local voice pipeline (task #17, done 2026-08-09) | `openWakeWord` (wake) + `pysilero-vad` (VAD) + `faster-whisper` (STT), all wired into `voice_pc_agent/wakeword.py` | all MIT/Apache-2.0 | **Built and fully verified, including live — see §5c-2.** TTS reuses the existing `MiniSpeaker` (edge-tts/SAPI) rather than adding `sherpa-onnx`/Piper as originally scoped here — no new TTS engine needed since responses already have a working, verified speech-output path (task #9). All three packages installed cleanly on Windows 11/Python 3.13 with real wheels, no build errors, confirmed live (not assumed from this row's original research). The custom "Nova" wake word is trained (Colab, `alfiedennen/openwakeword-colab-2026` fork — the official notebook is confirmed broken, training is Linux-only either way since `piper-phonemize` has no Windows wheels) and verified live with the owner's real voice. |
| Read for design only, never copy | `isair/jarvis` (`selection.py` tool router, `mcp_runtime.py` lifecycle) | **non-commercial, viral copyleft** | Its MCP-lifecycle design is now moot — superseded by the `fastmcp-slim` dependency above, which does the same job better (no per-query re-embedding bug) under a license NOVA can actually use. Its tool-router ideas (fail-open-to-full-catalogue, `toolSearchTool` mid-loop widener) are still worth reimplementing blind if the gate's tool list ever grows past ~15-20. |

**Two concrete environment changes this implied, before any of task #4/#7/#11 code was written:**
1. Bump the PC agent's own interpreter to **Python 3.12+** (for `aioamazondevices`) — turned out to be a non-issue: `pc-agent/.venv` was already Python 3.13.5 by the time task #10 landed (2026-08-08), confirmed live rather than assumed, so no bump was actually needed.
2. Windows-MCP needs its own **Python 3.14** venv regardless — it's a separate stdio subprocess either way, so this has zero interaction with #1.

## 5c-3. Dispatch made fully LLM-driven — the hardcoded fast paths are gone

`dispatcher.py`'s `handle()` used to answer "lock", "open <app>", and "what
time is it" itself, via regex + a hardcoded app-name dict (`_app_actions`),
entirely bypassing Codex. Real gap, named directly by the owner: any app not
already in that dict failed outright ("Open Settings", "Open Qbittorrent
App"), and a hardcoded intent-matcher never generalizes to phrasing nobody
anticipated. Every utterance now reaches Codex; the dispatcher has exactly
one coarse action left, `codex_read_only` ("may NOVA even ask Codex about
this at all").

**The consequence this surfaced, checked before implementing rather than
after:** the generic tools Codex would otherwise reach for to open an app or
lock the PC — Desktop Commander's `start_process`, Windows-MCP's `App` —
are both Tier 1 (ASK), a phone-tap approval up to two minutes. Removing the
hardcoded dict would have turned "open Settings" from "fails outright" into
"succeeds only after a 2-minute wait," which doesn't actually serve the
original complaint. Fixed by giving Codex a **7th gate upstream**,
`voice_pc_agent/actions_server.py` — three narrow, single-purpose, still-
Tier-0 tools: `lock`, `get_time`, and `launch_app(name)`. `launch_app` is
what actually generalizes past the old dict: alias table (for the handful
of apps with no discoverable App Paths entry, e.g. `ms-settings:` for
Settings) → `os.startfile()` via Windows' own App Paths registry (covers
most installs) → a Start Menu `.lnk` search (covers third-party apps that
install a shortcut but register no App Paths entry, e.g. qBittorrent) →
a clear error if none resolve. Verified live: `launch_app('settings')` and
`launch_app('qbittorrent')` — the exact two the owner reported failing —
both now resolve and actually launch (via `uri_alias` and
`start_menu_shortcut` respectively).

`policy.py` gained `ONGOING_ACTION_TOOLS` — deliberately a NARROWER set than
`GATE_UPSTREAM_TOOLS`, since `DispatchResult.took_real_action` (added §5c-2)
must not fire for a plain `get_time`/`cogmem_recall`/web-search call, only
for something that can leave a process/app running after the call returns
(`start_process`, `interact_with_process`, `App`, `launch_app`, `lock`).
Getting this distinction right mattered concretely: the wrong version would
have made the conversation-mode follow-up window (§5c-2) end after every
single informational answer, defeating the point of conversation mode.

## 5c-5. One answer device, and tiers that gate the moment of consequence

Three related problems, each confirmed against recorded data before being changed.

**The approval flood was structural.** Gating by tool name alone pinned every multi-mode tool at its worst mode, so "open File Explorer and go to Downloads" cost four separate phone approvals (`windows-mcp_Shortcut`/`Type`/`Click`/`App`, all `decision=ask` in the audit log). `PolicyEngine.evaluate()` now reads the call's arguments too — see SECURITY.md for the full rule table and the fail-closed guarantee. Section 6 below always described policy in argument terms ("inside the configured workspace" vs "outside"), so this is the implementation catching up, not a loosening. Measured after: the same request produces **zero** approvals; typing a message produces zero and the Enter that sends it produces exactly one.

**The same answer was reaching two devices from four independent sources** — the wake-word pipeline's 15s Echo ping firing alongside a Cast answer (6 of 7 recorded Echo events), `triggers.py` speaking the answer through both unconditionally, Codex calling `echo_announce` itself mid-turn, and Alexa's "On it." preceding a Cast answer elsewhere. Fixed by routing on channel rather than patching each source: `local_voice.py` provides `LocalVoice` (SAPI + stdlib `winsound`, zero new dependencies) and `EchoVoice`, both exposing the same `async say(text) -> float` interface `MiniSpeaker` already had, so call sites swap with no other change. The wake-word and trigger channels answer on this PC; the Alexa channel answers on the Echo that heard the request. The Chromecast path is behind `ENABLE_CAST_SPEAKER` (default off) and Codex no longer gets the Echo speech tools by default (`ENABLE_CODEX_ECHO_TOOLS`).

**Away-alerts are now a different thing from answers.** `notify.py`'s `send_away_alert()` takes a short summary and never the answer text — phone push (reusing `approvals.py`'s existing ntfy transport) plus a short Echo ping, with the Echo suppressed when the Echo is already the answer device. Previously `triggers.py` passed the full `result.spoken` into the Echo *and* spoke it, which is why every trigger firing said the same sentence twice.

`LocalVoice.say()` blocks until playback actually finishes, so it returns a true end-of-audio time rather than the Cast path's estimate — which matters more now that the speaker and the microphone are the same machine, since `_discard_pending_audio` uses that value to decide how much mic audio to discard as self-hearing.

## 5c-4. Three phases built from the codex-triggers/cogmem-llm research: a ready-ping, real embeddings, a native trigger engine

Follow-through on §5c's "understanding only, not integrated" research findings, once the owner asked to actually build from them.

**Output-ready notification (invented, not from either researched repo)**: `wakeword.py` fires a short Echo announcement the moment a slow (≥15s) Codex call finishes, before the full spoken answer plays on the Cast speaker — "if I'm busy doing something else, I can go and check it" (the owner's own framing). Factored into a shared `notify.py` helper, reused by the trigger engine below.

**Real embeddings for cogmem**: Ollama + `nomic-embed-text` installed locally; `cogmem_server.py` overrides `embed()` on the already-constructed LLM client instance in place — `complete()`/reasoning untouched, still the offline stub. Deliberately not a switch to the `improved` branch researched in §5c (that also rewrites five core files for capabilities not asked for); `LLMClient.embed()` being a plain overridable method made this a one-method fix instead. Verified with a genuinely keyword-free semantic query, not a substring match.

**A native trigger engine, not a codex-triggers port**: the researched Node/TS project needs Node ≥24 + pnpm and exists to run arbitrary sandboxed code — not what was asked for (call NOVA on a schedule or webhook). Built natively in Python instead: `triggers.py` (`TriggerStore` + `TriggerScheduler`, same SQLite/lock pattern as `audit.py`) and `triggers_server.py` (an 8th gate upstream so triggers are voice/Codex-manageable, not config-file-only). A fired trigger's message goes through the identical `Dispatcher.handle()` a voice command uses — same tiers, same audit log, same approval wait, deliberately re-evaluated at fire time rather than pre-approved at creation (see SECURITY.md for what that means for an unattended 3am approval).

"Reachable from your phone too" reused the existing Worker relay rather than adding a tunnel: `worker/src/index.ts` gained a `POST /trigger` route gated by a new shared `TRIGGER_TOKEN` (same pattern as `APPROVAL_TOKEN`/`/approve`), relaying `{name, token}` blind over the same authenticated WebSocket every command already uses — the Worker never learns which triggers exist or validates their individual tokens, only that the caller holds NOVA's shared webhook credential. The PC agent's own `TriggerStore.verify_webhook()` does the real per-trigger check. Not yet deployed — needs `wrangler secret put TRIGGER_TOKEN` and a real deploy before it works outside local testing.

## 6. Confirmation tiers (the design for task #7 — write this down now so #4 and #11 build against a stable contract)

| Tier | Examples | Gate |
|---|---|---|
| **0 — auto-run** | Reads, greps, searches, screenshots, window focus, media control, opening allowlisted apps, workstation lock | None. Runs immediately, logged. |
| **1 — push-approve** | Writing/editing files inside the configured workspace, running a build or test suite, installing a package, **committing an action (Enter-to-send, launching an arbitrary executable)** | Push notification (ntfy.sh or equivalent) showing *what* will happen; user taps approve/deny from anywhere. Action blocks until answered or times out (deny-by-default on timeout). |
| **2 — PC-only, never voice** | `git push`, deletes outside the workspace, credential/secret use, shutdown, sending messages/emails, payments | Voice/remote can *propose* this action; it can only be committed by a human physically at the PC. No remote approval path exists for this tier, by design. |

Every action, regardless of tier, gets one line in the audit log (task #7):
timestamp, utterance, resolved action, tier, decision, outcome.

**Tiers are evaluated per CALL, not per tool name** (see §5c-5). The table
above describes operations, and an operation is a tool plus its arguments —
`FileSystem(mode="list")` and `FileSystem(mode="delete")` are tier 0 and
tier 2 respectively, from the same tool. One deliberate revision to the
tier-2 row: "sending messages/emails" is no longer reliably tier 2, because
UI automation is now tier 0 and the gate cannot tell a click on "Send" from
any other click. That trade is documented in SECURITY.md.

**Implemented 2026-08-08.** `pc-agent/voice_pc_agent/policy.py` (the tier
table + `PolicyEngine.evaluate()`), `audit.py` (the SQLite log described
above), `approvals.py` (the ntfy push transport, correlated by a UUID
against a pending-`Future` map), and `worker/src/index.ts`'s `/approve`
route (relays the Approve/Deny decision to the PC over the existing
WebSocket, authenticated by a new `APPROVAL_TOKEN` secret — separate from
`PC_TOKEN`/`ALEXA_INGRESS_TOKEN` since it's embedded in a push notification
body). Originally wired through dispatcher-level tier-0 actions (`lock`,
`open_app`, `codex_read_only`) with no tier-1/2 entries yet; task #11 added
those as it wired in real MCP tool names. `lock`/`open_app` were later
removed as dispatcher-level actions (see §5c-3 below) — `codex_read_only`
and every real upstream tool name (including `nova-actions_lock`/
`launch_app`/`get_time`) are what populate the table now. An action name not
in the table fails closed to tier-2/deny; see `policy.py`'s own docstring.

## 7. Resuming this project (the handoff prompt)

If you are a fresh agent/session picking this up, use this prompt verbatim as
your first message to yourself, or have the human paste it in:

```
You are continuing work on NOVA (Neural Operations Voice Assistant) at
C:\Users\naman\Desktop\alexa-echo-bots. Before doing anything:
1. Read spec.md in full — it has the vision, architecture, platform
   constraints, decisions log, task roadmap, and confirmation-tier design.
2. Read logs.md in full, oldest entry first, newest last — it has the
   actual development history, including what was tried, what broke, and
   why. Do not skip this; spec.md is the plan, logs.md is what actually
   happened, and they can diverge.
3. Check the live TaskList (TaskList tool) for current status — it is the
   source of truth over spec.md's task table, which is a human-readable
   mirror and may lag.
4. Confirm your read of the current state and the next pending, unblocked
   task before writing any code.
5. Follow the confirmation-tier design in spec.md §6 for anything you build
   that can act on the PC — do not invent a different gating scheme.
6. When you finish a task, append a dated entry to logs.md in the existing
   format (see logs.md's own header) and update the TaskList. An agent that
   skips logs.md will duplicate work or contradict a decision someone
   already made for a reason.
```

## 8. Non-negotiable constraints (repeat, because these get lost in long threads)

- **Never** let a voice command reach a raw shell. Named actions only.
- **Never** treat "reliable" as "add more moving parts." Prefer deleting a
  redundant path (see the Lambda decision) over documenting it as a fallback.
- **Never** wire Windows-MCP/Desktop Commander tools ahead of the
  confirmation gate landing in code (§5, §6) — this was asked twice and
  confirmed twice by the owner; do not relitigate it.
- **Never** commit `.env`, `auth.json`, or any worker/relay secret.
- **Always** ship new capability behind an explicit off-by-default flag
  (the `ENABLE_PI_AGENT` convention) until it's been run and verified once.
