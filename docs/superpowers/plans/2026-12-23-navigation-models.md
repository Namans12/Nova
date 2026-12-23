# Claude and Ollama can navigate too

**Asked for:** NOVA should be able to use the PC (read the screen, click, type, switch apps) through Ollama or Claude as well as Codex, without API keys. One setting picks which model does it.

## Design

`NAVIGATION_MODEL` in `.env`:

| Value | Who uses the screen | Who does files and everything else the local model can't |
|---|---|---|
| `codex` (default) | Codex | Codex |
| `claude` | Claude | Claude |
| `ollama` | the local model | Codex |

- "Ask Codex to ..." and "ask Claude to ..." pick a model for one request, whatever the setting.
- With `ENABLE_LOCAL_MODEL=true` the local model still answers ordinary requests. Requests that clearly use the screen, such as "click the Format menu" or "scroll down", go to the model that navigates.
- `ollama` needs `ENABLE_LOCAL_MODEL=true`. If Ollama isn't running, Codex takes over, as it does now.

**Claude** runs as the official `claude -p`, signed in with the owner's plan. Its login is never read, copied or passed to another program. `--tools ""` removes its own tools and `--strict-mcp-config` leaves only NOVA's gate, so approvals, Stop, the click check and dry run work as for Codex. API-key variables are removed from its environment, so it can't switch to paid API use. Without the gate it can only answer in words.

**Ollama** gets seven screen tools on top of what it has: `Snapshot`, `Click`, `Type`, `Scroll`, `Shortcut`, `Wait` and `App`. A snapshot is text with coordinates, so the model needs tool calling but not vision. It does need more than Ollama's usual 4k context. `python -m voice_pc_agent.local_model_check` measures whether a model is good enough before it gets the mouse.

**The request goes to Pi and Claude on standard input, not on the command line.** On Windows `pi` is a `.CMD` file, so its arguments pass through `cmd.exe`. That can cut them at a line break, which would lose the conversation history and memory notes, and it can treat characters such as `&` as commands. The history can contain text from web pages.

**Not chosen:** signing in to Claude inside Pi (Anthropic doesn't allow other tools to use a Claude plan login), and choosing the model automatically per request (hard to predict, and a wrong guess costs a whole turn).

**Not in this change:** Antigravity. Added on 2026-12-24, see `logs.md` and SECURITY.md.

## Tasks

- [x] `models.py`: how to start Pi and Claude. Tests: exact restrictions, nothing spoken on the command line, no keys in Claude's environment
- [x] Routing, `NAVIGATION_MODEL`, "ask Claude to ...". Tests: the table above, every voice phrase, Ollama down, the gate off
- [x] Screen tools and rules for the local model. Tests: only those seven, only when chosen
- [x] `local_model_check.py`. Tests with a stand-in for Ollama
- [x] Real `claude -p` behind the real gate: finishes a task of several steps, can't reach anything else, waits for a slow approval, stops when told
- [x] Independent review, then fix what holds up
- [x] `.env.example`, `README.md`, `SECURITY.md`, `logs.md`, `docs/windows-checklist-navigation.md`
