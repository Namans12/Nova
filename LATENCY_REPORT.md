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

## Highest-impact next changes

1. Add narrowly bounded, audited fast paths for common Tier-0 commands:
   `open Chrome`, `open Spotify`, `open folder`, `lock`, and `what time is it`.
   Ambiguous requests must remain on Qwen/Codex and the same policy/audit path.
2. Cache the selected Echo device in `echo_server.py`; refresh only on an
   authentication or device failure instead of refreshing on every response.
3. Add one correlation ID and stage timestamps across Worker receipt, broker
   enqueue, PC receipt, dispatch, tool completion, and speech completion.
4. Consider a persistent local model/session only after the fast paths and
   device cache are measured.

## Constraints

Fast paths must call the existing audited narrow tools in `actions_server.py`;
they must not bypass the policy engine or expand arbitrary shell access.
