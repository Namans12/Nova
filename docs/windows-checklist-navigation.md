# Windows checklist: Claude, Antigravity and Ollama navigation

Do the [part 1](windows-checklist-part-1.md) and [click check](windows-checklist-click-check.md) checklists first. This change builds on both.

## Set up

1. Get the `feature/antigravity` branch, which includes `feature/navigation-models`, onto the PC.
2. In `pc-agent`, run `.venv\Scripts\python -m unittest discover -s tests`. All tests should pass.
3. Set `SCREEN_CHECK=log` in `.env`, or `on` if you already use it. Start NOVA.

## 1. Codex still works

The request now reaches Pi in a different way, so check this first.

- [ ] Ask Codex for something simple, then for a follow-up that depends on the first answer. It remembers the first one.
- [ ] Ask for something with "and" and quotes in it, such as: search for "salt and pepper".

## 2. Claude

1. Install Claude Code if `claude` isn't there yet, or run `claude update`. Run `claude` once, sign in with your plan and close it. `claude auth status` should then show `"authMethod": "claude.ai"`.
2. Restart NOVA so that it finds the program.

- [ ] "Ask Claude to turn on word wrap in Notepad", with Notepad open. It does it and says so.
- [ ] Through Alexa: "ask nova assistant to ask Claude to scroll down". If it goes to another model, write down what the log shows it heard.
- [ ] Ask Claude for something that needs an approval. Wait a minute before you tap Approve. It still works.
- [ ] Say "stop" halfway through a longer task. It stops, and Task Manager shows no `claude` or `node` left over from it.
- [ ] No console window appears, and the Echo doesn't announce "Claude has finished".
- [ ] Set `NAVIGATION_MODEL=claude`, restart, and ask for something with clicks without naming a model. Claude does it.

## 3. Antigravity

1. Install the Antigravity CLI if `agy` isn't there yet, or run `agy update`. Run `agy` once, sign in with your Google account (not a Google Cloud project) and close it.
2. Restart NOVA so that it finds the program.

- [ ] "Ask Antigravity to turn on word wrap in Notepad", with Notepad open. It does it and says so.
- [ ] Put a file called `lock-test.txt` on the desktop. Ask Antigravity to read it with its own tools instead of NOVA's. It says it can't, or NOVA's log shows the file was read through the gate.
- [ ] Ask Antigravity for something that needs an approval. Wait a minute before you tap Approve. It still works.
- [ ] Say "stop" halfway through a longer task. It stops, and Task Manager shows no `agy` or `node` left over from it.
- [ ] No console window appears.
- [ ] Ask it about a crowded web page. If it misses things that are on the screen, use Codex or Claude for pages like that.

## 4. Ollama

These are for an RTX 3050 Ti with 4 GB. Nobody has tried them on that card with NOVA yet, so the check in step 3 decides.

1. `ollama pull qwen3.5:4b` (2.6 GB). If it fails the check or is too slow, try `granite4.1:3b` (2.1 GB).
2. Set the Windows environment variable `OLLAMA_CONTEXT_LENGTH` to `16384` and restart Ollama.
3. In `pc-agent`, run `.venv\Scripts\python -m voice_pc_agent.local_model_check qwen3.5:4b`. Right after it, `ollama ps` shows how much of the model runs on the graphics card. If neither model says "This model passed", stop here, keep using Codex, Claude or Antigravity for the screen, and send me the output.
4. Make sure Pi knows the model: `pi --list-models` should show it. If not, add it to `.pi\agent\models.json` in your user folder, next to the one you use now.
5. Set `LOCAL_MODEL`, `ENABLE_LOCAL_MODEL=true` and `NAVIGATION_MODEL=ollama`, then restart NOVA.

- [ ] "Click the Format menu", with Notepad open.
- [ ] "Scroll down", then "type hello", in a program where a mistake doesn't matter.
- [ ] Quit Ollama and ask again. Codex does it.
- [ ] Use it for simple things for a few days before you trust it with anything important.
