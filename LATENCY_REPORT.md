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

## Next measurement

Run the owner acceptance matrix and compare `total_ms` in `pc-agent/agent-error.log`
with the previous baseline. If ordinary natural-language requests remain slow
after the fast paths, consider a persistent local model/session; do not add it
before measuring because it increases memory and lifecycle complexity.

## Constraints

Fast paths call the existing narrow tools in `actions_server.py` only after a
policy evaluation and audit record; they do not expand arbitrary shell access.
