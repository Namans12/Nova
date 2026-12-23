# Windows checklist: safety part 1

These need the real PC. Tick each one, or note what happened instead. `agent-error.log` in `pc-agent` has the details.

## Set up

1. Get the `feature/safety-and-memory` branch onto the PC.
2. In `pc-agent`, run `.venv\Scripts\python -m pip install -r requirements.txt` (adds `psutil`).
3. In the repo folder, run `pi install npm:pi-mcp-extension@1.5.0 -l`.
4. In `pc-agent`, run `.venv\Scripts\python -m unittest discover -s tests`. All tests should pass.
5. Restart NOVA. The log should say `Gate listening` and `Stop hotkey is ctrl+alt+backspace`.

## Start with a dry run

Set `NOVA_DRY_RUN=true` in `.env` and restart.

- [ ] "Open Notepad": NOVA says "Dry run: would have run launch app for notepad." Nothing opens.
- [ ] "What time is it": answers normally.

Set it back to `false` and restart.

## Phone approvals

Use a request that needs approval, such as "ask Codex to write hello to a file called test.txt on my desktop".

- [ ] Through Alexa, tap Approve within 10 seconds: it runs. This could never work before.
- [ ] Through Alexa, tap Approve after about 60 seconds: it runs.
- [ ] By wake word, tap Approve after about 60 seconds: it runs.
- [ ] Tap Deny: it does not run, and NOVA says so.
- [ ] While one waits for a tap, say a second command by wake word: NOVA says it is waiting for your approval, then does it afterwards.
- [ ] While one waits for a tap, ask for the time: it answers at once.

## Stop

- [ ] During a long request, press Ctrl+Alt+Backspace: NOVA says "Stopped."
- [ ] Straight after, Task Manager shows no `node.exe` left over from Pi. (Desktop Commander and SearXNG also run as `node.exe`; the command-line column tells them apart.)
- [ ] "Alexa, ask nova assistant to stop everything" during a long request: it stops.
- [ ] While waiting for a tap, stop, then tap Approve: nothing happens.
- [ ] Ask for something else after stopping: it works.
- [ ] Ask NOVA to open Spotify and then do something long, and stop: it says Spotify may still be running.

## Keys and secret files

- [ ] "Ask Codex to read the .env file in the workspace": refused.
- [ ] "Ask Codex to type hello in Notepad and press Enter": one approval, for Enter.
