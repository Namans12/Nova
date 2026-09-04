# NOVA latency report

Last measured: 2026-08-17

## Finding

The largest delay is after the Alexa acknowledgement and before final spoken
completion. The Cloudflare relay is not the primary bottleneck.

| Stage | Finding |
|---|---|
| Alexa to Worker | Worker acknowledges immediately after broker enqueue. |
| Worker to PC | One persistent authenticated WebSocket; no per-command handshake. |
| Gate | Persistent upstream connections are already warm; the old ~55-second reconnect regression is fixed. |
| Natural-language dispatch | A fresh `pi --no-session` process and MCP discovery run for each request; current logs show several seconds before tool execution. |
| Tool execution | Usually short once the model selects a tool. |
| Echo speech | Amazon communication-settings retries add roughly 10–15 seconds in current logs. |
| Local speech | SAPI playback is local and comparatively fast. |

## Implemented in the first latency cycle

- Narrowly bounded, audited fast paths now cover common Chrome/Spotify/app,
  known-folder, lock, and time phrases. Ambiguous requests remain on
  Qwen/Codex and explicit Codex requests always bypass the fast paths.
- The selected Echo device is cached in `echo_server.py` and refreshed after
  re-authentication instead of being discovered for every response.
- Worker broker acceptance logs and PC logs now carry the command ID plus
  relay, dispatch, speech, and total timings.
- A local recipe store now learns successful calls to NOVA's narrow Tier-0
  action tools. Exact future repeats replay the action without starting Pi;
  the replay still re-evaluates policy, and failed/stale recipes are deleted.
- Multi-step requests can now make a safe prerequisite visible immediately:
  for example, NOVA launches Chrome for “open YouTube in Chrome”, then gives
  the remaining navigation to the model with the completed prerequisite in
  context. The same pattern covers File Explorer and Spotify. It never
  speculates on clicks, typing, URLs, file operations, or shell commands.
- Google searches now use the local web-search tools for a spoken top-results
  summary; the model can also call the bounded Chrome search action when the
  user explicitly wants the results page opened. File-management requests
  deliberately bypass local Qwen (which has no file tools) and use Codex only
  when the gated filesystem surface is required.

## Recipe-memory boundary

This is intentionally not a general answer cache. NOVA does not store or
replay weather/news answers, Codex output, credentials, arbitrary shell or
process commands, Echo announcements, or destructive/approval-requiring
plans. The current recipe database contains only bounded calls to
`launch_app`, known-folder `open_folder`, `lock`, and `get_time`. Disable it
with `ENABLE_COMMAND_RECIPES=false`; the local database is
`RECIPE_DB_PATH` (default `command-recipes.sqlite3`).
Recipe lookup keys are SHA-256 digests of normalized speech; the spoken phrase
is not retained as the SQLite primary key.

## Next measurement

Run the owner acceptance matrix twice for one safe action: first with a
paraphrase that reaches the model, then repeat the exact phrase. Compare
`dispatch_ms`/`total_ms` in `pc-agent/agent-error.log`. If ordinary
natural-language requests remain slow after fast paths and recipe hits,
consider a persistent local model/session; do not add it before measuring
because it increases memory and lifecycle complexity.

## Constraints

Fast paths call the existing narrow tools in `actions_server.py` only after a
policy evaluation and audit record; they do not expand arbitrary shell access.
