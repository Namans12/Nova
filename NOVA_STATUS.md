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
- `pc-agent`: built-in `unittest` suite passes (3 tests).
- `pc-agent`: scheduled task `NOVA Voice Agent` reports last result `0` and the
  local gate is listening on port `8790`.
- `pc-agent`: after deliberately stopping the live NOVA child, the new
  foreground restart loop brought it back, restored port `8790`, and logged a
  fresh relay connection.
- `pytest` is not installed in the PC agent environment; do not report a
  pytest run as a failure of the application.

## Gaps that remain

1. **Release provenance.** Cloudflare's version list currently ends at the
   August 10 deployment (`8625b73d-8921-49ff-b95c-d6569b0f15ac`), while the
   working tree contains later source changes. The live system works, but the
   deployed artifact and repository are not yet one reproducible release.
2. **Owner security gate.** `OWNER_PERSON_ID` is optional and has not been
   enabled. Alexa household voice recognition must be configured first, then
   the owner's `personId` must be captured and stored as a Worker secret.
3. **Tier-1 approval configuration.** Approval behavior is fail-closed, but a
   real `NTFY_TOPIC`/`APPROVAL_TOKEN` setup is not part of the always-on
   baseline unless explicitly configured in the local `.env`.
4. **Audio acceptance.** Echo speech has been reached through the relay, but
   the end-to-end latency and the “one answer device” behavior still need an
   owner-by-ear acceptance check after a cold restart.
5. **Repository hygiene.** The worktree contains a large set of uncommitted
   modifications, generated logs, vendored/submodule content, and deleted
   legacy Lambda files. It needs a deliberate release commit; blindly adding
   everything would risk committing credentials or generated artifacts.

## Next milestone: reproducible, self-healing NOVA release

The next outcome is not another capability. It is: “after a reboot, the exact
tested Worker and PC agent start, reconnect, and recover from a child crash,
with a documented release and a visible health check.” The supervisor and
health-check portions are now implemented and verified; release provenance
and the scoped commit remain.

### Execution cycle

1. Separate source from generated/runtime files and make a scoped release
   commit. Keep `.env`, session data, SQLite databases, logs, models, and
   caches ignored.
2. Deploy the current Worker source after the dry-run, record its version ID,
   and smoke-test `/health`, Alexa launch, and one safe command.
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

## Latency baseline

The parallel audit found the dominant delay is not Alexa or Cloudflare:

- The relay and warm gate are already persistent and generally sub-second to
  command acceptance.
- A fresh `pi --no-session` process and MCP tool discovery are started for each
  natural-language request, adding several seconds before execution.
- Echo output performs Amazon communication-settings retries, adding roughly
  10–15 seconds after the PC action completes.
- Local SAPI playback is not the bottleneck.

The next performance cycle should implement narrowly bounded audited fast paths
for common safe actions, cache the selected Echo device, and add stage timing.
See [LATENCY_REPORT.md](LATENCY_REPORT.md) for the evidence and priorities.

## Baseline commands

```powershell
cd C:\Users\naman\Desktop\alexa-echo-bots\worker
npm run typecheck
npx wrangler deploy --dry-run

cd ..
& .\pc-agent\.venv\Scripts\python.exe -m unittest discover -s .\pc-agent\tests -p 'test_*.py'
Get-ScheduledTask -TaskName 'NOVA Voice Agent'
Get-NetTCPConnection -LocalPort 8790 -State Listen
```
