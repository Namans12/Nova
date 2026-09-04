# NOVA baseline

Last verified: 2026-08-17 (Asia/Calcutta)

This file is the hand-off baseline for the NOVA project. It records what has
been demonstrated, what is merely configured, and the next milestone. Do not
use a successful broker `202/accepted` response as proof that the PC completed
an action; completion must be verified in the PC agent log or audit database.

## Verified complete

- Alexa Development skill invokes as `nova assistant` on the Echo after the
  device locale was aligned to English (US).
- Alexa requests are signature-checked by the Cloudflare Worker and reach the
  `/alexa` endpoint.
- The PC agent connects outbound to `/connect` and stays behind the local
  scheduled task. The direct WebSocket path is explicitly selected in
  `pc-agent/voice_pc_agent/__main__.py` to avoid the Windows proxy failure that
  produced `WinError 5`.
- Echo command flow was verified live: LaunchRequest, IntentRequest, broker
  delivery, PC dispatch, and a Chrome launch audit entry.
- The local MCP gate is listening on `127.0.0.1:8790`; local Qwen routing and
  explicit Codex routing have unit coverage.
- The deployed design includes the policy/audit gate, Durable Object turn
  history, local memory/search integrations, Alexa location lookup for weather,
  Echo/Claude/Codex notification hooks, scheduled/webhook triggers, and the
  local NOVA wake-word channel. These features are not all individually
  re-tested in this baseline.

## Current verification results

- `worker`: `npm run typecheck` passes.
- `worker`: `npx wrangler deploy --dry-run` passes.
- `pc-agent`: built-in `unittest` suite passes (14 tests), including the
  audited fast path, opaque recipe keys, safe recipe replay/learning, and
  hybrid prerequisite preparation checks.
- `pc-agent`: scheduled task `NOVA Voice Agent` is running, the local gate is
  listening on port `8790`, and `health-nova.ps1` reports green.
- `pc-agent`: after deliberately stopping the live NOVA child, the new
  foreground restart loop brought it back, restored port `8790`, and logged a
  fresh relay connection.
- `pytest` is not installed in the PC agent environment; do not report a
  pytest run as a failure of the application.
- Cloudflare Worker release `a8be8db1-8335-4af2-b135-b0914a8334ce` is deployed
  with broker-acceptance timing logs; `/health` returns `{ "ok": true }`.

## Gaps that remain

1. **Owner security gate.** `OWNER_PERSON_ID` is optional and has not been
   enabled. Alexa household voice recognition must be configured first, then
   the owner's `personId` must be captured and stored as a Worker secret.
2. **Tier-1 approval configuration.** Approval behavior is fail-closed, but a
   real `NTFY_TOPIC`/`APPROVAL_TOKEN` setup is not part of the always-on
   baseline unless explicitly configured in the local `.env`.
3. **Audio acceptance.** Echo speech has been reached through the relay, but
   the end-to-end latency and the “one answer device” behavior still need an
   owner-by-ear acceptance check after a cold restart. The new logs expose
   relay, dispatch, speech, and total timings for that check.
4. **Repository hygiene.** The worktree still contains generated logs, runtime
   state, and unrelated cloned projects outside the scoped release; these
   remain intentionally uncommitted.

## Next milestone: reproducible, self-healing NOVA release

The next outcome is not another capability. It is: “after a reboot, the exact
tested Worker and PC agent start, reconnect, and recover from a child crash,
with a documented release and a visible health check.” This milestone is now
complete for the current release; the remaining work is security/audio
acceptance and the latency milestone.

### Execution cycle

1. **Done:** scoped release commit `dd09fc8`; secrets, runtime state, logs,
   models, caches, and unrelated clones were excluded.
2. **Done:** Worker release `df4666dd-608c-4637-8146-90cbb570f325` deployed and
   `/health` smoke-tested successfully.
3. **Done:** `start-nova.ps1` now owns a foreground child and restarts it after
   failures; recovery was verified by terminating the live child.
4. **Done:** `health-nova.ps1` checks Worker reachability, WebSocket
   registration, gate port `8790`, scheduled-task state, and the newest relay
   connection without printing secrets.
5. Run the cold-start acceptance matrix: Echo launch, Chrome launch, explicit
   Codex read-only request, local wake-word request, and one denied Tier-1/Tier-2
   request. Record result and latency in this file.
6. Enable `OWNER_PERSON_ID` only after the owner has completed Alexa voice
   recognition; then repeat the acceptance matrix with an unrecognized voice.

## Latency milestone

The latency cycle is implemented and live:

- Exact, bounded phrases for opening common apps, opening known folders,
  locking the PC, and reading the time call the existing Tier-0 action
  implementations directly after a policy/audit decision. Explicit “ask
  Codex ...” requests and ambiguous phrases still use the normal Pi path.
- Echo device selection is cached between responses and invalidated on
  re-authentication, avoiding repeated Amazon device-discovery calls.
- Worker and PC logs now include the command ID and relay/dispatch/speech/
  total timing stages without logging tokens.
- A local SQLite recipe store learns successful narrow Tier-0 action calls.
  Exact repeats skip Pi/LLM startup, re-run the current action through policy,
  and delete themselves if the replay fails. It never stores arbitrary shell,
  destructive, approval-requiring, web-answer, or Codex-output plans.
- The scheduled task was restarted and `health-nova.ps1` is green with gate
  port `8790` and a fresh relay connection.
- The scheduled-task supervisor uses raw `cmd.exe` redirection and a scoped
  orphan preflight. Windows may leave descendants briefly after a task stop,
  but the next start removes only the previous NOVA tree before reconnecting;
  health checks can read fresh relay timestamps.
- Chrome launches now select the existing `Default` profile and suppress the
  first-run profile chooser. Resolution checks literal Windows install paths,
  registry App Paths, and PATH because Task Scheduler can expose a different
  environment from an interactive shell. The bounded “open YouTube in Chrome”
  preparation opens the approved YouTube URL directly; known folders use
  Explorer's explicit new-window switch so an already-open folder does not
  mask success.
- The deterministic command catalog accepts Alexa's slot-only noun phrases
  (for example `YouTube in chrome`, `downloads folder in file explorer`, and
  bare `GitHub`) before recipe or model routing. Fixed browser destinations
  are limited to YouTube, Google, GitHub, Gmail, and ChatGPT; arbitrary URLs
  remain outside this fast path.
- Google search phrases such as `search on Google for weather in Noida` now
  route through the local web-search path for a spoken top-results summary;
  the model also has a bounded Tier-0 Chrome `/search?q=...` action available
  when opening the Google results page is explicitly useful. Search queries
  are never stored in the recipe database.
- File-management phrases are automatically escalated from local Qwen to the
  full Codex/gated tool surface. Reads, lists, and searches remain automatic;
  writes/copies/moves require approval; deletes remain manual-only.

The next measurement is an owner-by-ear test of a model-selected safe action
followed by the exact repeat, plus `open Chrome`, `open Spotify`, one arbitrary
natural-language request, and one explicit Codex request. Compare the PC
`dispatch_ms`/`total_ms` values before adding a persistent model session.

## Latency baseline

The parallel audit found the dominant delay is not Alexa or Cloudflare:

- The relay and warm gate are already persistent and generally sub-second to
  command acceptance.
- A fresh `pi --no-session` process and MCP tool discovery are started for each
  natural-language request, adding several seconds before execution.
- Echo output performs Amazon communication-settings retries, adding roughly
  10–15 seconds after the PC action completes.
- Local SAPI playback is not the bottleneck.

See [LATENCY_REPORT.md](LATENCY_REPORT.md) for the evidence, recipe boundary,
and measurement plan.

## Baseline commands

```powershell
cd C:\Users\naman\Desktop\alexa-echo-bots\worker
npm run typecheck
npx wrangler deploy --dry-run

cd ..
& .\pc-agent\.venv\Scripts\python.exe -m unittest discover -s .\pc-agent\tests -p 'test_*.py'
& powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File .\pc-agent\health-nova.ps1
Get-ScheduledTask -TaskName 'NOVA Voice Agent'
Get-NetTCPConnection -LocalPort 8790 -State Listen
```
