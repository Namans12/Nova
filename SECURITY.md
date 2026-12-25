# Security boundary

Speech is an untrusted input channel. A person in the room, a speaker playing
a video, or an Alexa misrecognition can submit a command. Treat this project as
a remote-control plane, not as a shell or an unattended coding agent.

The included dispatcher accepts a small named-action allowlist. Pi/Codex is
read-only and limited to `VOICE_WORKSPACE`; it never receives an instruction
to run arbitrary shell commands. Keep `ENABLE_PI_AGENT=false` until the
transport and device authentication are working.

## Voice ID gating (task #16)

"A person in the room" or "a speaker playing a video" (the line above) is a
real, not hypothetical, threat model once the assistant can act on the PC.
`worker/src/voice-id.ts`'s `isOwnerAuthorized()` closes that gap for anyone
who enables it: with `OWNER_PERSON_ID` set, only Alexa's recognized owner
voice profile can reach `RunCommandIntent`/`CodexIntent`. Fails closed, same
convention as every tier in this document — a missing `personId` (voice
profiles not set up, or Alexa couldn't identify the speaker) is treated
identically to the wrong speaker, not as a pass. Off by default; leaving
`OWNER_PERSON_ID` unset preserves the original any-recognized-voice behavior.
Deliberately does not gate `AMAZON.HelpIntent`/`CancelIntent`/`StopIntent`/`FallbackIntent`
— those carry zero action risk regardless of who's speaking, so gating them
too would only make the assistant less usable for no security benefit.

## Local wake-word pipeline (task #17)

`voice_pc_agent/wakeword.py` opens a real, always-listening microphone on
the PC the moment `ENABLE_LOCAL_WAKE_WORD=true`. It feeds recognized speech
into the exact same `Dispatcher.handle()` Alexa commands go through — same
policy gate, same audit log, same tiers — so nothing about the confirmation
gate design changes for this channel. One deliberate decision worth being
explicit about: commands from this channel are still evaluated as
`Origin.VOICE`, not `Origin.LOCAL`, even though the microphone is physically
attached to the PC. `Origin.LOCAL` was designed for genuine in-person
confirmation (spec.md); anyone within earshot of this mic can trigger the
wake word, the same threat model as a person in the room with an Echo — so
Tier 2 actions stay denied-over-voice here exactly like they do for Alexa.
Loosening that would require real speaker verification first, which this
module does not implement; it is not gated to the owner's voice the way
Voice ID gating (above) gates the Alexa channel.

### Conversation mode deliberately weakens the wake-word gate

After NOVA answers, the pipeline keeps listening for about six seconds and
will dispatch whatever it hears **without a second wake word** — that is the
whole point of conversation mode, and it is a real, intentional reduction in
how much intent is required to reach the dispatcher. Anyone (or anything —
a TV, a speakerphone) making speech-like sound in the room during that
window can get an utterance dispatched.

What still holds the line:

- Every follow-up turn goes through the identical policy/tier/audit path as
  any other command. Tier 1 still needs an out-of-band approval tap, Tier 2
  is still denied over voice. The window changes *how easily a turn starts*,
  not *what a turn is allowed to do*.
- The window only opens after a real wake word and a real answer, never from
  a cold start, and it closes the moment nobody speaks.
- `_MAX_FOLLOWUP_TURNS` (8) caps how far a single wake word can run
  unattended, so continuous background speech cannot keep the loop alive
  indefinitely.
- Audio captured while NOVA is speaking is discarded before the window
  opens (`_discard_pending_audio`), so the pipeline cannot hear its own
  answer through the speaker and dispatch it back to itself.
- The window never opens after a turn that invoked a real upstream gate
  tool (`DispatchResult.took_real_action`) -- found live: opening Spotify
  left it playing music through the PC's own speakers well after NOVA's
  confirmation ended, and the follow-up window heard that music and
  dispatched a transcription of it as a bogus next command. The wake word
  is required again after any turn that took a real action; only pure
  informational answers can lead into a follow-up.

Set `ENABLE_LOCAL_WAKE_WORD=false` to turn the whole channel, and therefore
this window, off.

## The confirmation gate (task #7)

Every action the dispatcher performs, including today's harmless ones, is
first evaluated by `pc-agent/voice_pc_agent/policy.py` and logged to a local
SQLite audit trail (`pc-agent/voice_pc_agent/audit.py`, path set by
`AUDIT_DB_PATH`). Three tiers, in order of risk:

* **Tier 0 (auto)** — reversible, no confirmation: locking the PC, opening an
  allowlisted app, the read-only Codex fallback.
* **Tier 1 (ask)** — needs a human to tap Approve/Deny from anywhere before
  it runs. The push goes out over [ntfy](https://ntfy.sh) (`NTFY_TOPIC` in
  `.env`); the decision comes back through the Worker's `/approve` endpoint,
  authenticated by the `APPROVAL_TOKEN` secret, and is relayed to the PC over
  the same WebSocket used for commands. If `NTFY_TOPIC` is blank, tier-1
  actions are **denied**, not silently allowed — approvals must be explicitly
  configured before anything is gated behind them for real.
* **Tier 2 (manual)** — can be proposed by voice but never approved by voice.
  There is deliberately no remote-approval path for this tier; only a human
  physically at the PC can commit it.

An action name the policy engine has never seen defaults to Tier 2 / deny —
fail closed, never fail open, on anything unrecognized. Every tool from every
upstream must be added to the tier table in `policy.py` explicitly; nothing
is auto-allowed by omission.

## The gate: device control, memory, web search, proactive speech (tasks #5, #6, #10, #11, #15)

Eight upstreams are proxied through NOVA's own gate MCP server
(`pc-agent/voice_pc_agent/gate/`) — Desktop Commander and Windows-MCP (real
device control), cogmem (durable memory), SearXNG and DuckDuckGo (web
search), an aioamazondevices wrapper (proactive Echo speech), and NOVA's own
`nova-actions` (lock/launch_app/get_time, narrow Tier-0 replacements for
dispatcher-level fast paths removed when dispatch became fully LLM-driven —
see spec.md §5c-3) and `nova-triggers` (timed/event trigger management, see
below). Every tool
from every upstream was listed live from the actually-installed version and
classified individually, not guessed from documentation. **Naming**: once a
second upstream is mounted, FastMCP's proxy prefixes every tool name by its
server key (`desktop-commander_write_file`, `windows-mcp_App`) instead of
re-exposing bare names — verified live 2026-08-08, and reverified at three,
five, and six upstreams as more were added. The tier table and
`gate/middleware.py`'s hard-deny list use these server-prefixed names, since
that's what the gate's own `PolicyGateMiddleware` actually receives.

### Tiers are argument-aware, not name-only

The gate originally classified each tool by **name alone**, which forced
every multi-mode tool to be pinned at its single most dangerous mode:
`FileSystem` was Tier 2 because it can delete, so listing a folder was
denied too; `Click`/`Type`/`Shortcut`/`App` were Tier 1, so one ordinary
request ("open File Explorer, go to Downloads") cost **four separate phone
approvals** — verified in the audit log.

`PolicyEngine.evaluate()` now also reads the call's arguments
(`policy.py`'s `_ARG_RULES`), keyed on discriminators read out of the
actually-installed package source, not documentation:

| Tool | Key | Tier 0 | Tier 1 | Tier 2 |
|---|---|---|---|---|
| `windows-mcp_FileSystem` | `mode` | `read`, `list`, `search`, `info` | `write`, `copy`, `move` | `delete` |
| `windows-mcp_Process` | `mode` | `list` | — | `kill` |
| `windows-mcp_Registry` | `mode` | `get`, `list` | — | `set`, `delete` |
| `windows-mcp_App` | `mode` | `launch`, `switch`, `resize` | `launch_executable` | — |
| `windows-mcp_Type` | `press_enter` | `false` | `true` | — |
| `windows-mcp_Shortcut` | `shortcut` | everything else | anything containing Enter (except `shift+enter`), `alt+s`, `shift+delete`, `alt+f4`, `win+r`, `win+x` | — |
| `windows-mcp_Type`, `MultiEdit` | the text | one line | contains a line break, which Windows-MCP types as Enter | — |
| any file tool | the path | — | — | a file that holds keys or passwords (below) |
| `desktop-commander_write_file` | `mode` | `append` | `rewrite` | — |

This is the implementation catching up to what section 6 of `spec.md`
always specified — it described policy in argument terms ("writes *inside
the configured workspace*" vs "deletes *outside* the workspace") from the
start; the engine simply couldn't see arguments until now.

`Click`, `Move`, `MultiSelect`, `MultiEdit` and
`desktop-commander_create_directory` moved from Tier 1 to Tier 0 outright.
`PowerShell`, `start_process`, `interact_with_process`, `edit_block`,
`move_file`, `force_terminate`, `kill_process`, `set_config_value` and
`reset_memory` are all deliberately **unchanged** — verified in source that
`PowerShell` and `start_process` take only a free-form command string, so
there is no discriminator to gate them by.

**Fail-closed is preserved.** A rule may only ever *tighten*, except for the
tools listed in `_ARGUMENT_CLASSIFIED` whose static entry exists purely as
a pessimistic placeholder. A missing, unknown, or malformed argument falls
back to the stricter outcome — `FileSystem` with no `mode`, an unrecognised
`mode`, or a non-string `mode` all still resolve to Tier 2/deny. An unknown
tool name still fails closed. All 51 of these cases are asserted in tests.

**What this deliberately costs.** Making `Click` Tier 0 means that, with
`SCREEN_CHECK=off` (the default), NOVA can click *anything* on screen without
asking, including an on-screen "Send" or "Delete" button. The Enter rules
catch Enter-to-send but **not** click-to-send. The owner accepted this in
exchange for removing the approval flood. `SCREEN_CHECK=on` closes most of it.
`Shortcut`'s denylist is a speed bump on the obvious escalation path
(`win+r` → Run dialog → arbitrary execution), not an exhaustive boundary.

### What is under a click (`SCREEN_CHECK`)

Before `Click`, `Type`, `MultiSelect` or `MultiEdit`, the gate asks Windows'
accessibility service what is at each point (`screen_check.py`,
`windows_ui.py`). It asks for approval if the click would press a button, link
or menu item with a risky word (send, delete, pay, allow and similar), press
OK, Yes or Continue in a window about one of those, or if it can't tell what is
there within 0.5 s. Text fields, list items, checkboxes and tabs stay free.

- The phone shows the control and window: `Click "Send" in "WhatsApp"?`
- Just before clicking it moves the pointer there and looks again, because
  some apps show Delete or Archive only under the pointer. If the control is
  not the one approved, or a free click would now land on something risky,
  nothing is clicked.
- Several clicks in one call are refused unless they only select list items or
  checkboxes, or only fill in text fields. Any other click can change what the
  next one lands on.
- `label` arguments are refused, because the gate can't tell what they point to.
- `log` looks and records but never asks. `off` doesn't look at all.

What it does not catch: apps that mislabel their buttons, or label them in a
language other than English; a dialog that asks "Delete this?" in its text but
not in its title; a button named only with a symbol such as an arrow; pressing
a focused button with the space bar; filling in several fields at once, if
typing in one opens something over the next; and something appearing in the instant
between the last look and the click. An approval covers the button, not what it
sends: if the window's title doesn't change, NOVA can't tell that the chat or
the message did. Button and window names are sent through ntfy, like the rest
of an approval request.

### Files that hold keys or passwords

`.env` files, `auth.json`, private keys, anything in `.ssh` and browser
password and cookie stores (`_SECRET_FILE_NAMES` in `policy.py`) are denied to
every file tool, however the path is written, and so is searching hidden
files. Pi's own `read,grep,find,ls` are no longer offered when the gate is on,
because they bypassed this and the audit log.

A content search prints matching lines, so the gate adds patterns to it that
leave out hidden files and every secret file (`narrowed_arguments` in
`policy.py`).

What this does not catch: a secret kept in a file with an ordinary name, and a
file opened in an app and read off the screen.

### One command at a time, and Stop

Every channel goes through `runner.py`, which runs one command at a time. The
gate accepts a tool call only while the command it belongs to is running, so
an approval tapped after that command ended does nothing. For the same reason
it refuses calls from anything other than a running NOVA command, such as Pi
started by hand in this folder.

Stop (`STOP_HOTKEY`, or "stop" / "cancel everything" on any channel) denies
pending approvals, drops waiting commands and ends the model's processes. If
those can't be confirmed gone, the gate stays shut until NOVA restarts. Other
schedules due at the same moment are skipped until their next time. Stop
does not close apps or programs already started, and one tool call already
under way may finish.

An approval lasts 120 s and one tool call 120 s. Pi waits 300 s for the gate
(`requestTimeoutMs` in `.pi/mcp.json`). The gate does not start if these don't
fit inside each other, because Pi would report a failure while the approved
action still ran.

### Safe command recipes

NOVA may remember successful calls to its narrow Tier-0 actions
(`launch_app`, known-folder `open_folder`, `lock`, and `get_time`) so an exact
future repeat can skip a fresh LLM/MCP startup. A replay still evaluates the
current policy, calls the current implementation, and deletes the recipe if
the action fails. Recipes never include arbitrary shell/process calls,
approval-requiring plans, web answers, Echo announcements, or Codex output.
The database stores only bounded action arguments and an opaque SHA-256 digest
of normalized speech as the lookup key; the spoken phrase is not stored as the
primary key. Set `ENABLE_COMMAND_RECIPES=false` to disable this optimization.

**Desktop Commander** (26 tools):

* **Tier 0**: `get_config`, `get_file_info`, `get_more_search_results`,
  `get_recent_tool_calls`, `get_usage_stats`,
  `give_feedback_to_desktop_commander`, `list_directory`, `list_processes`,
  `list_searches`, `list_sessions`, `read_file`, `read_multiple_files`,
  `read_process_output`, `start_search`, `stop_search`.
* **Tier 1**: `create_directory`, `edit_block`, `get_prompts`,
  `interact_with_process`, `move_file`, `start_process`, `write_file`,
  `write_pdf`.
* **Tier 2**: `force_terminate`, `kill_process`, `set_config_value`.

`set_config_value` can rewrite Desktop Commander's own blocked-commands and
allowed-directories lists at runtime — a real, documented policy-engine
bypass — so it is hard-denied in `gate/middleware.py` unconditionally, not
just via its tier-table entry. `move_file` and Windows-MCP's `Move` are always
refused there too, whatever the lists here say.

**Windows-MCP** (20 tools, each a multi-mode dispatcher). These are the
starting tiers, set by a tool's most dangerous mode. The argument rules above
then lower the safer modes and raise the riskier keys and text:

* **Tier 0**: `Click`, `Clipboard`, `DisplayInventory`, `Move`, `MultiEdit`,
  `MultiSelect`, `Notification`, `Scrape`, `Screenshot`, `Scroll`, `Shortcut`,
  `Snapshot`, `Wait`, `WaitFor`.
* **Tier 1**: `App`, `Type`.
* **Tier 2**: `FileSystem` (bundles `delete(recursive=True)` under the same
  name as read/list), `PowerShell` (arbitrary command execution), `Process`
  (bundles `kill` under the same name as list/info), `Registry` (bundles
  write/delete under the same name as read).

**cogmem** (11 tools, task #5, the owner's own repo vendored as a git
submodule). Tier 0 covers `recall`, `read_graph`, `stats`, `set_project`,
`find_notes`, `remember`, `forget`, `save_steps` and `consolidate`. `forget`
hides one note and NOVA says which one. The rest:

* **Tier 1**: `forget_old` — bounded time-based decay, shielded by
  importance/access, but a genuine reduction in what's recallable.
* **Tier 2**: `reset_memory` — wipes every memory, the entire entity graph,
  and all skills. Cogmem's own web UI gates this exact action behind a
  `confirm()` dialog; the gate does the same, one level up.

Tier 0 doesn't mean the model may call them. `find_notes`, `remember`,
`forget`, `save_steps`, `set_project` and `consolidate` are only for NOVA
itself, acting on
what the owner said (`OWNER_ONLY_TOOLS` in `policy.py`). Otherwise a web page
could talk the model into saving a false note or hiding a true one. The model
isn't offered them, and the gate refuses them if it calls one anyway. Triggers
don't count as the owner, because the model can create triggers.

What is kept, and where it goes:

* Notes, saved steps and their vectors are in `pc-agent/cogmem-memory.sqlite`,
  not encrypted. Vectors are computed by Ollama on the same PC.
* Forgetting hides a note from every search but leaves the text in that file.
  Automatic notes are deleted after 90 days. `reset_memory` deletes everything.
* "Remember that ..." refuses text that looks like a password, PIN, token or
  card number. That check goes by patterns, so it can miss one, and it only
  keeps the text out of the notes: the sentence itself still passes through
  Alexa and the Worker's conversation history like any other.
* Before this change the model could save notes. Those are never added to
  requests automatically, and NOVA says so when it reads one out.
* Saved steps name apps and buttons, never typed text. Button names come from
  the screen, so a web page can choose them. The model gets them as a hint, and
  every call it makes is still checked by the gate.
* With `ENABLE_AUTO_MEMORY=true`, up to five matching notes go with each
  request to the model that answers it, which can be Codex in the cloud. When it
  is `false`, only steps the owner saved are sent. Either way the model can
  search notes itself with `recall`.
* Automatic notes hold what the owner asked and a list of actions such as
  "opened notepad, clicked, typed". They never include the model's answer, typed
  text, search terms or button names.

**Web search** (6 tools, task #6, SearXNG primary + DuckDuckGo zero-infra
fallback): every tool is Tier 0 — read-only information lookups with no
side effect on this machine or any account, matching the Tier-0 example list
in the confirmation-tier design below, which names "searches" explicitly.

**Proactive Echo speech** (3 tools, task #10, `aioamazondevices` wrapping
the owner's own Amazon account rather than a Smart Home skill + AWS Lambda):
`list_devices`, `speak`, and `announce` are all Tier 0, the same risk class
as Windows-MCP's `Notification` tool — instantaneous and audible, not
destructive or costly. This module never sees a real password: `register_echo.py`
is a standalone, one-time, interactive script the owner runs themselves
(prompts for email/password/OTP directly in their own terminal); confirmed
by reading `aioamazondevices`' own source that the runtime path NOVA's gate
actually uses (`login_mode_stored_data()`) never touches the password at
all, only the session tokens that one-time run produces
(`pc-agent/echo-login-data.json`, gitignored).

### Timed and event triggers (Phase 3) deliberately re-check tiers at fire time, not creation time

`pc-agent/voice_pc_agent/triggers.py`/`triggers_server.py` (two more gate
upstreams: `nova-actions` and `nova-triggers`) let NOVA create schedule
("every morning at 7...") and webhook ("when this URL is POSTed...")
triggers that dispatch a stored message through `Dispatcher.handle()` —
the exact same policy/audit/approval path as a spoken command.

**Creating a trigger is Tier 0, unconditionally — the risk decision is
deferred to when it fires, on purpose.** A trigger's own message is
evaluated fresh every time it fires, exactly like a live voice command
would be. This means a trigger whose message needs Tier-1 approval will
correctly pause for that approval on every firing — including at 3am, with
nobody there to tap approve. An unanswered approval behaves exactly like
any other unanswered approval in NOVA: it denies on timeout, logged,
nothing runs. This is accepted, not a gap to close — the alternative
(letting triggers bypass approval, or requiring it only once at creation
time) would either weaken the tier system for an unattended actor or create
a trigger that "was safe when created" but drifts unsafe if the policy
table changes later. If unattended Tier-1 actions turn out to be wanted
routinely, the fix is a new, explicit tier for "pre-approved, unattended"
actions — not silently loosening this one.

**Webhook triggers are reachable from anywhere, including a phone, by
design** — the owner explicitly asked for this. Two independent secrets
gate this, not one: the Worker's `/trigger` route requires `TRIGGER_TOKEN`
(a single shared secret, set via `wrangler secret put`, gating the route
itself — same pattern as `APPROVAL_TOKEN` gating `/approve`), and each
individual trigger has its own randomly-generated token
(`secrets.token_urlsafe(24)`, compared with `secrets.compare_digest` to
resist timing attacks) that only the PC agent ever sees or checks — the
Worker relays `{name, token}` blind, it cannot itself tell a valid
per-trigger token from an invalid one. Losing the shared `TRIGGER_TOKEN`
exposes the *route*; a caller still needs a real trigger's own token to
fire anything. Losing one trigger's own token exposes only that one
trigger, not every trigger NOVA has.

Pi connects to the gate as an MCP client (`pi-mcp-extension`, project-scoped
via `.pi/settings.json`); its own raw `bash`/`write`/`edit` tools are
deliberately excluded from every invocation that has the gate enabled, since
those bypass the gate entirely — see `dispatcher.py`'s `_ask_model()` for the
exact `--tools` allowlist this depends on. Pi applies its own further
sanitization on top of the gate's names (hyphens to underscores, 64-char
truncation with a hash suffix past that) — `dispatcher.py`'s
`_pi_visible_tool_name()` reimplements `pi-mcp-extension`'s real
`buildToolName()` exactly, so the allowlist always matches what Pi will
actually call.

Claude (`NAVIGATION_MODEL=claude`, or "ask Claude to ...") runs as the official
`claude` program, signed in with the owner's plan. NOVA never reads or passes on
that login. `models.py` starts it with:

- `--tools ""`: none of its own tools, so no shell, files or web access.
- `--strict-mcp-config` with only the gate, and `--restricted`: the owner's
  Claude Code settings, hooks, plugins and `CLAUDE.md` files don't apply.
- `--permission-mode dontAsk`: any tool that isn't listed is refused. The tools
  only the owner may use are blocked by name, and the gate refuses them too.
- An empty folder to run in, and a space after every `@` in the text it gets.
  Claude Code opens a file written as `@name` in a prompt by itself, so a web
  page mentioning `@.env` could otherwise have got past the gate.
- API keys, other providers' settings and NOVA's own secrets removed from its
  environment. Before each request NOVA also runs `claude auth status`, and
  refuses if Claude Code is signed in with an API key instead of a plan.

Antigravity (`NAVIGATION_MODEL=antigravity`, or "ask Antigravity to ...") runs as
the official `agy` program, signed in with the owner's Google account. NOVA never
reads or passes on that login. It has no switch that turns everything else off,
so `models.py` uses three layers, all in a temporary folder:

- An agent file that replaces Antigravity's own tools and the owner's other
  connectors with the gate. If that file isn't found, `agy` refuses to start.
  Three small helpers remain: `list_resources`, `read_resource`, `manage_task`.
- A hook that refuses every tool except the gate's, which covers those helpers.
  Antigravity lets a call through if a hook crashes, so this isn't the only layer.
- Session settings that deny commands, files and web access. Permissions the
  owner saved in Antigravity still apply, but a deny always wins over them. A
  saved rule that asks about or denies MCP tools blocks NOVA's too, and NOVA says so.

It also gets a space after every `@`, no API keys, no Google Cloud settings and
none of NOVA's secrets. AI credits are off, and NOVA refuses to use it if it is
signed in with a Google Cloud project. Two things to know: Antigravity still
starts the owner's other connectors in the background, although the model can't
use them, and it keeps every request and tool result in
`~/.gemini/antigravity-cli`, with no option to turn that off.

A local model (`NAVIGATION_MODEL=ollama`) gets seven screen tools: `Snapshot`,
`Click`, `Type`, `Scroll`, `Shortcut`, `Wait` and `App`. It never gets
PowerShell, processes, the registry or file changes. Small models make more
mistakes and are easier to mislead with text on a web page, so turn
`SCREEN_CHECK` on before using one.

`nova-steps_do` lets a model do up to 10 screen steps in one call. It is NOVA's own
tool and does nothing by itself: every step goes through the gate as a separate
call, with the same rules, click check, approval, dry run, Stop and audit row as
if the model had made it. The steps belong to the command that asked for them,
so they stop with it. It finds controls by their whole name, and stops at the
first step that fails or could mean several controls. The local model doesn't get it.

Names come from what Windows-MCP reads, and a web page chooses its own names. A
page made for it could show a false "Save" that points somewhere else on the
screen. That is also true for a model that clicks by position. `SCREEN_CHECK=on`
looks at what is really there before each click, so use it for pages you don't trust.

NOVA reads the screen itself before a request that seems to be about it, and sends
the text to the chosen model, marked as information and not instructions. It goes
by words such as "click", "turn on" and "this page", so it sometimes sends a screen
that wasn't needed. The model could already ask for the same text. The local model
isn't sent it.

With `KEEP_MODEL_READY=true` the model's program is started early, in the same
way and with the same limits, and waits without a request. It answers one request
and is then replaced, so requests don't share a conversation. It is ended when
NOVA stops, and after four hours or at midnight a new one is used.

The request, conversation history, notes and screen go to `pi`, `claude` and `agy` on
standard input. On Windows `pi` is a `.CMD` file, so its arguments pass through
`cmd.exe`, which could treat characters in them as commands.

Before adding an action:

1. Make it a named intent with fixed parameters, never a speech-to-shell pass-through.
2. Classify it in `policy.py`'s tier table before wiring it anywhere else.
   Reversible and read-only only at Tier 0; changes, deletion, credential use,
   payment, publishing, shutdown, or external communication belong at Tier 1
   or 2, never Tier 0.
3. Keep secrets in Cloudflare secret stores and the PC's `.env`, never in
   source, session logs, or Alexa speech responses. That now includes
   `APPROVAL_TOKEN` and, if self-hosting ntfy instead of using ntfy.sh, its
   own access credentials. `NTFY_TOPIC` belongs here too: the Approve button in
   each notification carries `APPROVAL_TOKEN`, so anyone who knows the topic can
   see requests and approve them.
4. Review Windows Firewall rules for the Home Mini media server. It must be LAN-only.
5. Rotate all relay secrets (`PC_TOKEN`, `ALEXA_INGRESS_TOKEN`, `APPROVAL_TOKEN`)
   if a machine, deployment log, or configuration export might have exposed one.

The direct Alexa HTTPS endpoint validates Alexa's `Signature-256`, certificate
URL, request timestamp, and configured Skill ID before forwarding commands.
Keep `ALEXA_SKILL_ID` in a Worker secret and configure it before enabling the
skill.
