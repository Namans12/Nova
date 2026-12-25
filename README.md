# NOVA - Neural Operations Voice Assistant

This project turns an Alexa custom skill into NOVA (Neural Operations Voice
Assistant), a deliberately constrained remote control for a Windows PC. The
Echo carries speech in, Cloudflare relays the command over an outbound
WebSocket, and the PC either handles a small set of safe commands immediately
or asks Pi to use the ChatGPT/Codex subscription already associated with your
OpenAI account. The Google Home Mini is used for spoken completion messages.

```text
Echo -> Alexa skill (HTTPS, invocation: NOVA) -> Cloudflare Worker / Durable Object
                                      ^                 |
                                      |                 v
                           PC agent (outbound WSS) -> dispatcher -> Pi/Codex
                                      |
                                      +-> cast spoken result -> Google Home Mini
```

## What is intentionally supported in v0

* `Alexa, ask NOVA to lock the computer`
* `Alexa, ask NOVA to open Chrome`
* `Alexa, ask NOVA to open VS Code`
* `Alexa, ask NOVA to ask Codex to summarize the current repository`
* `Alexa, ask NOVA <anything else>` — no "ask Codex" prefix required. Any
  utterance that doesn't match a fast-path action above falls through to the
  same read-only agent. The wake phrase for reaching Codex is no longer
  "codex" specifically; the agent it reaches, and what it's allowed to do,
  is unchanged.

The first commands are local allowlisted actions. Codex requests — whether
explicitly prefixed or the general fallback — are **read only**: Pi is
invoked with only `read`, `grep`, `find`, and `ls`. This prevents a voice
recording, TV, or guest from turning into arbitrary shell access. Add
write/edit capability only after you have built a separate local confirmation
flow (see `spec.md` for the planned design — tasks #7 and #11).

## Prerequisites

* An Amazon developer account for the Alexa custom skill.
* A Cloudflare account, Wrangler, and a Workers-enabled zone/account.
* Python 3.11+ on the Windows PC.
* Node.js 22.19+ (the current Pi minimum) to install Pi.
* Echo and Google Home Mini on the same LAN as the PC.

## 1. Connect Pi to the existing Codex account

Install Pi, launch it once from the PC, then type `/login` and choose
**ChatGPT Plus/Pro (Codex)**. Complete the browser or device-code flow using
the same ChatGPT account you use for Codex. Pi stores its refreshable OAuth
credential in its own user-only `~/.pi/agent/auth.json`; do not copy a Codex
desktop credential or add it to this repository.

```powershell
npm install --global @earendil-works/pi-coding-agent
pi
# In Pi: /login -> ChatGPT Plus/Pro (Codex)
```

Verify the account before starting the agent:

```powershell
pi --provider openai-codex --no-session -p "Reply with: Codex connection is ready."
```

Pi's OAuth flow requires a ChatGPT Plus or Pro subscription. It is a
subscription login, not an `OPENAI_API_KEY` integration.

## 2. Deploy the relay

The included Wrangler migration uses a SQLite-backed Durable Object. That is
the backend available to new namespaces on the Workers Free plan.

```powershell
cd worker
npm install
npx wrangler secret put PC_TOKEN
npx wrangler secret put APPROVAL_TOKEN
npm run deploy
```

`PC_TOKEN` authenticates the outbound PC agent WebSocket. The Worker's
separate `/command` HTTP endpoint uses `ALEXA_INGRESS_TOKEN`; the direct
HTTPS Alexa endpoint below does not use it. `APPROVAL_TOKEN` authenticates
the `/approve` endpoint hit by the ntfy push notification's Approve/Deny
buttons (task #7, see `SECURITY.md`) — use a different random value than
the other two secrets, since this one is embedded in a push notification
body rather than kept purely server-side. Copy the deployed Worker URL for
the Alexa endpoint.

## 3. Configure the Alexa HTTPS endpoint

In the Alexa Developer Console, create a Custom skill and import the files in
`alexa/skill-package/`. The manifest points to the deployed Cloudflare Worker:

`https://voice-codex-relay.namanshrimal12.workers.dev/alexa`

The Worker validates Alexa's request signature, timestamp, and skill ID before
relaying a command. After creating the skill, copy its Skill ID and store it as
a Worker secret:

```powershell
cd worker
npx wrangler secret put ALEXA_SKILL_ID
```

Paste the Skill ID when prompted, then redeploy the Worker. The `workers.dev`
hostname uses a Cloudflare wildcard TLS certificate. In Alexa's endpoint
settings, select **My development endpoint is a sub-domain of a domain that has
a wildcard certificate from a certificate authority**. No AWS Lambda or AWS
account is needed.

### Rename the invocation to NOVA

The local interaction model now uses `nova assistant` as its invocation name.
Alexa generally requires a two-word English invocation name; a one-word name
such as `nova` may require proof that it is a unique brand. In the
Alexa Developer Console open **Build > Interaction Model > JSON Editor**, paste
the contents of `alexa/skill-package/interactionModels/custom/en-US.json`, save
the model, and choose **Build Model**. The old `desktop pilot` invocation will
remain active until this build completes.

## 4. Run the PC agent

An AI agent on the PC can install and test NOVA for you: see
[docs/windows-agent-setup.md](docs/windows-agent-setup.md).

```powershell
cd pc-agent
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env: Worker URL, PC token, Home Mini name, fixed LAN IP, and set
# ENABLE_PI_AGENT=true after verifying the Pi/Codex login.
python -m voice_pc_agent
```

### Confirmation gate (task #7)

Tier-0 actions (lock, open app, the read-only Codex fallback, and every
Tier-0 gate tool below) work with no further setup — they're already routed
through the policy engine and logged to `AUDIT_DB_PATH` (default
`audit-log.sqlite3`). Tier-1 actions (writes, builds, running processes —
see the gate section below for the first real ones) need the approval
transport configured or they're denied outright:

1. Pick a long, random `NTFY_TOPIC` in `.env` and treat it like a password:
   anyone who knows it can see your approval prompts and also approve them,
   because the Approve button carries what it needs, `APPROVAL_TOKEN` included. The free hosted `NTFY_BASE_URL=https://ntfy.sh`
   default needs no setup; point it at a self-hosted `ntfy.exe` instead if
   you'd rather approval prompt text never leaves your own network.
2. Install the [ntfy Android/iOS app](https://ntfy.sh) (or subscribe to the
   topic in a browser at `https://ntfy.sh/<your-topic>`) and subscribe to
   the same topic, so the Approve/Deny push actually reaches you.
3. Set `APPROVAL_TOKEN` in `.env` to the same value as the Worker secret of
   the same name from step 2 above.

See `SECURITY.md` for the tier definitions and `spec.md` section 6/7 for the
full design.

### The gate: device control, memory, web search, proactive speech (tasks #5, #6, #10, #11, #15)

NOVA's gate is a local MCP server that re-exposes SIX upstream servers —
Desktop Commander (files/processes/search), Windows-MCP (screen, keyboard,
mouse, clipboard, PowerShell, registry), cogmem (durable memory), SearXNG +
DuckDuckGo (web search), and an Echo wrapper (proactive speech) — with every
call passing through the same policy engine above before it reaches the real
tool. Pi connects to the gate as an MCP client rather than using its own raw
`bash`/`write`/`edit` (which would bypass the gate entirely).

**Setup, one time, per upstream:**

```powershell
# Desktop Commander + Windows-MCP (tasks #11/#15)
npm install -g @wonderwhy-er/desktop-commander
py -3.14 -m venv pc-agent\windows-mcp-venv
pc-agent\windows-mcp-venv\Scripts\pip install windows-mcp==0.8.5   # the version NOVA was checked with

# cogmem memory (task #5) -- vendored as a git submodule
git submodule update --init pc-agent/cogmem-llm
pc-agent\.venv\Scripts\pip install -r pc-agent\requirements.txt   # pulls in numpy

# Web search (task #6) -- SearXNG (Docker) + DuckDuckGo (zero-infra fallback)
npm install -g mcp-searxng
cd searxng
copy core-config\settings.yml.example core-config\settings.yml
# then edit settings.yml's secret_key to a real random value, e.g.:
python -c "import secrets; print(secrets.token_hex(32))"
docker compose up -d
cd ..

# Proactive Echo speech (task #10) -- one-time, interactive, run yourself
cd pc-agent
.venv\Scripts\python.exe register_echo.py
cd ..

# Point Pi at the gate
cd C:\Users\naman\Desktop\alexa-echo-bots
pi install npm:pi-mcp-extension@1.5.0 -l
```

Windows-MCP requires Python ≥3.14, kept in its own dedicated venv
(`pc-agent/windows-mcp-venv`) separate from this project's main `.venv` —
`gate/server.py` invokes it by that venv's absolute `windows-mcp.exe` path,
so it doesn't need to be on `PATH`. cogmem and the Echo wrapper both run
in-repo under this project's own main `.venv` instead (no extra interpreter
needed — cogmem's only real dependency is `numpy`). `register_echo.py`
prompts for your own Amazon email/password/OTP directly in your own
terminal — it is never sent anywhere by this codebase, and is never touched
again after that one interactive run; only the resulting session tokens
(`pc-agent/echo-login-data.json`, gitignored) are reused afterward. Set
`ECHO_DEVICE_NAME` if you have more than one Echo — leaving it blank targets
whichever device your account's API happens to list first, which may be a
multi-room group rather than a single physical speaker. SearXNG needs Docker
Desktop running; if it isn't, web search still works through the DuckDuckGo
fallback with zero infrastructure.

`aioamazondevices`' Speak/Announce calls don't actually send anything
themselves — they enqueue onto an internal batch buffer that a detached
background task flushes ~0.3s later, with no way to await it directly.
`echo_server.py`'s `speak()`/`announce()` sleep past that delay before
returning specifically so the real HTTP request completes before the calling
process can tear down the connection (found live: the first real test
returned `{"spoken": True}` with zero errors and made no sound at all).

### Codex completion announcements

Codex supports a user-level `notify` command for completed turns. This repo
includes `pc-agent/codex_notify.py`, which announces the short message
`Codex has finished your task.` on the configured Echo without sending the
prompt or response text to Amazon. Add the following to the user-level
`C:\Users\naman\.codex\config.toml` (replace the existing `notify` line):

```
notify = ["C:\\Users\\naman\\Desktop\\alexa-echo-bots\\pc-agent\\.venv\\Scripts\\python.exe", "C:\\Users\\naman\\Desktop\\alexa-echo-bots\\pc-agent\\codex_notify.py", "turn-ended"]
```

Restart Codex after changing this setting. The script is best-effort: Echo
authentication or network failures are logged but never make a Codex turn
fail. It also forwards the event to the native Codex notifier that was
already configured on this machine, when that runtime is still installed.

### Claude Code completion announcements

Claude Code supports user-level lifecycle hooks. The configured `Stop` hook
uses `pc-agent/claude_notify.py` to announce the fixed message `Claude has
finished your task.` on the configured Echo. It consumes the hook payload but
never sends Claude's prompt, response, or repository contents to Amazon. The
hook is stored in `C:\Users\naman\.claude\settings.json` and applies to Claude
Code on this Windows account, including the VS Code integration. It does not
configure the separate Claude desktop chat application's own notification UI.
The hook is best-effort and times out quickly so Echo connectivity cannot block
Claude Code.

The `-l` scopes the extension to this project only (`.pi/settings.json`),
not to every `pi` invocation on the machine. `.pi/mcp.json` (already in this
repo) points the extension at the gate on `127.0.0.1:8790`. Then in `.env`:

```
ENABLE_GATE=true
```

With `ENABLE_GATE=true`, `python -m voice_pc_agent` starts the gate
automatically alongside the relay loop, and the Codex fallback's `--tools`
allowlist widens to include every gate tool (still never Pi's own raw
`bash`/`write`/`edit` — see `dispatcher.py`'s `_ask_model()` for exactly which
flags this changes). Every tool across all eight upstreams is pre-classified
into tiers in `policy.py` — reads, screenshots, clipboard, notifications,
memory searches, web searches, Echo speech, locking/launching an app by
name, checking the time, and trigger management all auto-run; UI input
(clicks, keystrokes, app launches via the generic tools), DC writes/process
launches, and memory decay need approval; and DC's `force_terminate`/`kill_process`/
`set_config_value`, Windows-MCP's `FileSystem`/`PowerShell`/`Process`/
`Registry`, and cogmem's full memory wipe are never approved over voice
(`set_config_value` is also hard-denied in code regardless of the tier
table, since it can rewrite Desktop Commander's own safety lists at
runtime). See `SECURITY.md` for the complete, per-tool breakdown.

NOVA runs one command at a time. To stop it, press Ctrl+Alt+Backspace
(`STOP_HOTKEY`) or say "Alexa, ask nova assistant to stop everything". To see
what it would do without letting it change anything, set `NOVA_DRY_RUN=true`.

`SCREEN_CHECK` makes NOVA look at what is under each click and ask first if it
could send, delete, buy or allow something. It is off by default. Start with
`SCREEN_CHECK=log`, which never asks. After a few days, run
`.venv\Scripts\python -m voice_pc_agent.screen_check` in `pc-agent` to see how
often it would have asked, then decide whether to use `on`.

Verified live, 2026-08-08: mounting two or more upstream servers in the same
gate makes FastMCP's proxy prefix every tool name by server
(`desktop-commander_write_file`, `windows-mcp_App`) — a single upstream
re-exposes bare names instead, and this keeps holding as more upstreams are
added (confirmed again at three, five, six, and eight mounted at once). `policy.py`'s
tier table and `gate/middleware.py`'s hard-deny list use these
server-prefixed names, since that's what the gate's own middleware actually
sees. Pi applies a second, independent sanitization on top of that (hyphens
to underscores, 64-char truncation with a hash suffix on the one tool name
long enough to hit it) — `dispatcher.py`'s `_pi_visible_tool_name()`
reimplements that exactly, so the `--tools` allowlist Pi is given always
matches what Pi will actually call.

### Memory

With the gate on, say:

- "remember that my car is on level 3"
- "what do you remember about my car", or just "what do you remember"
- "forget that my car is on level 3"
- "remember how you did that", right after NOVA did something in several steps.
  Next time you ask for something similar, the model gets those steps as a hint.
  Clicks are only included if `SCREEN_CHECK` is `log` or `on`, because otherwise
  NOVA doesn't know what it clicked.

Through Alexa, start with "to": "ask nova assistant to remember that ...", "ask
nova assistant to tell me what you remember about ...". The skill passes nothing
on that starts with "what".

Notes are kept on this PC. Passwords, codes and card numbers are refused when
NOVA recognises them. Only you can save or forget notes: the model can only
search them. With Ollama running, notes are found by meaning, otherwise by
words.

`ENABLE_AUTO_MEMORY=true` also gives the model up to five matching notes with
each request, and keeps a short note of what NOVA did for 90 days. Notes that
match a request are sent to whichever model answers it, including Codex. First
run `.venv\Scripts\python -m voice_pc_agent.memory_check` in `pc-agent`, which
measures `MEMORY_MIN_SIMILARITY` for your PC.

### Which model uses the screen

`NAVIGATION_MODEL` in `.env` picks the model that reads the screen, clicks and
types. None of them needs an API key.

| Value | Uses the screen | Files and other bigger jobs |
|---|---|---|
| `codex` (default) | Codex, with your ChatGPT plan | Codex |
| `claude` | Claude, with your Claude plan | Claude |
| `antigravity` | Gemini in Google Antigravity, with your Google plan | Antigravity |
| `ollama` | your local model | Codex |

With `ENABLE_LOCAL_MODEL=true`, ordinary questions still go to the local model,
and clear screen requests ("click ...", "scroll down") to the model above. If a
request like "turn on word wrap" stays with the local model, name one:
"Ask Codex to ...", "ask Claude to ..." and "ask Antigravity to ..." (or "ask
Gemini to ...", if it is installed) choose for one request. Through Alexa: "ask nova assistant to ask
Claude to ...".

All of them reach the PC only through the gate, so approvals, Stop, the click
check, dry run and your notes work the same.

* **Claude:** install Claude Code, run `claude` once and sign in with your plan.
  NOVA starts that program and never sees your login. Requests count towards
  your plan's limits.
* **Antigravity:** install the Antigravity CLI, run `agy` once and sign in with
  your Google account, not a Google Cloud project. It reads only the first 9 KB
  or so of a screen, so use Codex or Claude for crowded pages. It also saves each
  request, with what it saw, in `.gemini\antigravity-cli` in your user folder.
* **Ollama:** set `LOCAL_MODEL`, then run
  `.venv\Scripts\python -m voice_pc_agent.local_model_check` in `pc-agent`. It
  tries the model on a pretend screen and says whether it's good enough. The
  model must support tools. It also needs at least 16,384 tokens of context,
  and Ollama gives it only 4,096 on graphics cards under 24 GB unless you set
  `OLLAMA_CONTEXT_LENGTH`. For a 4 GB graphics card, try `qwen3.5:4b` first, then
  `granite4.1:3b`.

### Speed

- "Click Save", "press Escape" and "scroll down" need no model, if exactly one
  thing on the screen has that name. Otherwise the model gets the request.
- When a request seems to be about the screen, NOVA reads the screen first and
  sends it along, to Codex, Claude or Antigravity. It goes by words such as
  "click", "turn on" or "this page", so "turn on the bedroom lights" sends the
  screen too. The local model still looks for itself.
- Those models can do up to 10 steps in one go and give the answer with the last
  ones. Each step still goes through the rules, the click check and approvals.
- `KEEP_MODEL_READY=true` starts the model's program ahead of your next request.
  It is off by default because the program stays in memory. It helps Antigravity
  most.

Measured on a Mac with a pretend Notepad, in seconds from the request to the
answer, without the time for speech. Windows and Codex haven't been measured yet.

| Request | Before | Now | With `KEEP_MODEL_READY` |
|---|---|---|---|
| "Turn on word wrap, then type hello", Claude | 12 | 7.4 | 7.0 |
| The same, Antigravity | 26 | 13 | 7.3 |
| "Click View" (Claude before, no model now) | 6 | 1.4 | 1.4 |

**Persistent memory (task #5)** also has a second half beyond cogmem: the
Cloudflare Worker's Durable Object SQLite storage (provisioned since the
first deploy, unused until now) keeps a rolling window of recent
utterance/response turns and attaches them to every command envelope it
relays to the PC agent, and the PC agent reports each result back over the
same WebSocket so the next command's history includes it. This gives Codex
short-term conversational continuity across a PC agent that is otherwise
stateless across restarts/reconnects — separate from, and complementary to,
cogmem's durable cross-session knowledge.

### Weather location

The Alexa skill requests only the device's country/region and postal code —
not the full address and not precise GPS. For physical Echo weather requests,
enable **Build → Tools → Permissions → Device Address → Country/Region &
Postal Code Only** in the Alexa Developer Console, grant the permission in
the Alexa app, then rebuild the skill. The Worker fetches that postal context
only for weather-like requests, passes it to Codex for the current answer, and
does not write it into the Durable Object conversation history. If permission
is unavailable, weather still falls back to Codex asking for a city or using
the information already present in the request.

### Voice ID gating (task #16)

By default, any voice that Alexa understands can issue commands. `worker/src/voice-id.ts`
adds an optional owner-only gate: set `OWNER_PERSON_ID` as a Worker secret and
only that Alexa `personId` can reach `RunCommandIntent`/`CodexIntent` — everyone
else gets "This assistant only responds to its owner." Off by default; unset,
nothing changes.

This requires Alexa's own household "Recognize My Voice" feature first
(Alexa app → More → Settings → Recognize My Voice → follow the voice-training
steps for your profile) — without it, `personId` is never present on any
request, and turning `OWNER_PERSON_ID` on before that would deny every command
from everyone, including you. Once that's set up:

```powershell
cd worker
npx wrangler tail
```

Speak a command once, read your own `personId` off the logged line (`Alexa
request verified`), then:

```powershell
npx wrangler secret put OWNER_PERSON_ID
```

### Local wake-word pipeline (task #17)

Alexa's platform has no open channel — every command is a fresh ~8s round
trip through the cloud (see spec.md section 3). This is a second, independent
voice channel that runs entirely on this PC: its own microphone, its own
wake-word detection, its own local speech-to-text, feeding straight into the
same `Dispatcher` every Alexa command already goes through (same tiers, same
audit log, same everything — see `voice_pc_agent/wakeword.py`'s own module
docstring for why that's deliberate).

Setup:

```powershell
pip install -r requirements.txt
```

In `.env`:

```
ENABLE_LOCAL_WAKE_WORD=true
```

That's enough to test it immediately — with no custom model trained yet,
it falls back to one of openWakeWord's bundled pretrained wake words
(`hey_jarvis` by default; see `WAKEWORD_FALLBACK_NAME` in `.env.example` for
the other options). Say "hey jarvis" near this PC's default microphone,
then your command.

**Training the real "Nova" wake word** can't happen on this Windows machine
directly — the official automated training notebook depends on
`piper-phonemize`, which has no Windows wheels at all (confirmed by trying
to install it; the notebook's own docs say the same). Use Google Colab
instead:

1. Open [`dscripka/openWakeWord`'s `notebooks/automatic_model_training.ipynb`](https://github.com/dscripka/openWakeWord/blob/main/notebooks/automatic_model_training.ipynb)
   in Colab (File → Upload notebook, or open directly from GitHub).
   If it fails to run due to a `torchaudio`/Python-version error (the
   official notebook is bit-rotted as of 2026), try the community fork
   [`alfiedennen/openwakeword-colab-2026`](https://github.com/alfiedennen/openwakeword-colab-2026)
   instead — unofficial, but built specifically to fix that breakage.
2. Set the target word to "Nova" and run all cells. Free-tier Colab (T4
   GPU) takes roughly 2.5 hours; training itself is lightweight (a small
   classifier head on a frozen feature extractor) — the real bottleneck is
   generating thousands of synthetic TTS samples, not the GPU step, so a
   faster GPU tier won't meaningfully speed this up.
3. Download the resulting `nova.onnx` and place it at
   `pc-agent\wakeword-models\nova.onnx` (create the folder if it doesn't
   exist — gitignored, it's a personal training artifact, not something to
   commit). No config or code change needed; the pipeline picks it up
   automatically and stops falling back to `hey_jarvis`.

Runs CPU-only by default (`WHISPER_MODEL=base.en`, sub-second transcription
latency, verified live on this machine) — no GPU required for actual
day-to-day use, only for the one-time Colab training step above.

To keep NOVA running after every Windows logon, install the per-user scheduled
task (no administrator account is required):

```powershell
powershell -ExecutionPolicy Bypass -File .\install-nova-task.ps1
```

The task runs `start-nova.ps1`, reconnects to the relay, and restarts after a
failure. The PC must be powered on and connected to the Internet for commands
to be fulfilled.

The PC only makes an outbound TLS connection, so this design needs no port
forwarding. Ensure the PC firewall permits the selected `MEDIA_PORT` from the
local network, and set `LAN_IP` to its stable LAN address rather than an
auto-detected VPN address.

NOVA is intentionally not an unrestricted shell. Every action — allowlisted
app launches, workstation lock, the Codex fallback, and (with `ENABLE_GATE=true`)
Desktop Commander's and Windows-MCP's tools — passes through the same tiered
policy engine and audit log described above.

Web-search requests also need a provider. The Codex subscription login used by
Pi is working for repository questions, but it is not an OpenAI API key. A web
search implementation can use the OpenAI Responses API `web_search` tool (with
an API key and usage billing) or a separately configured search provider.

## Security model

* Alexa signs requests directly to the Worker, which verifies the signature,
  timestamp, certificate, and skill ID itself before relaying to the PC.
* The PC authenticates its WebSocket with a different bearer token.
* No raw shell command is accepted from speech.
* Codex, Claude and Antigravity get no useful tools of their own when the gate is
  on. With the gate off, Codex can only read files in the workspace and the other
  two can only talk. Logs contain command categories, not tokens.
* Never commit `.env`, `auth.json`, or worker secrets.

See [SECURITY.md](SECURITY.md) before expanding the allowlist.
