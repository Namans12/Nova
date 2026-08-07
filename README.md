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

The first commands are local allowlisted actions. Codex requests are **read
only**: Pi is invoked with only `read`, `grep`, `find`, and `ls`. This prevents
a voice recording, TV, or guest from turning into arbitrary shell access. Add
write/edit capability only after you have built a separate local confirmation
flow.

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
npm run deploy
```

`PC_TOKEN` authenticates the outbound PC agent WebSocket. The legacy Lambda
adapter also uses `ALEXA_INGRESS_TOKEN`, but the direct HTTPS Alexa endpoint
does not. Copy the deployed Worker URL for the Alexa endpoint.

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

NOVA is intentionally not an unrestricted shell. The current release supports
allowlisted app launches, workstation lock, and read-only Codex repository
questions. Windows-MCP is installed separately on this PC, but it is not yet
connected to the voice path because its screen, keyboard, mouse, and PowerShell
tools have full system access. We will put those tools behind explicit
confirmation and an audit log before enabling them.

Web-search requests also need a provider. The Codex subscription login used by
Pi is working for repository questions, but it is not an OpenAI API key. A web
search implementation can use the OpenAI Responses API `web_search` tool (with
an API key and usage billing) or a separately configured search provider.

## Security model

* Alexa signs requests to the Lambda; the Lambda authenticates separately to
  the Worker.
* The PC authenticates its WebSocket with a different bearer token.
* No raw shell command is accepted from speech.
* All Codex requests are restricted to a configured workspace and read-only
  Pi tools. Logs contain command categories, not tokens.
* Never commit `.env`, `auth.json`, Lambda environment exports, or worker
  secrets.

See [SECURITY.md](SECURITY.md) before expanding the allowlist.
