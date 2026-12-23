# Windows checklist: click check

Do the [part 1 checklist](windows-checklist-part-1.md) first. This change uses its approvals and Stop.

## Set up

1. Get the `feature/click-check` branch onto the PC.
2. In `pc-agent`, run `.venv\Scripts\python -m pip install -r requirements.txt` (adds `comtypes`).
3. In `pc-agent`, run `.venv\Scripts\python -m unittest discover -s tests`. All tests should pass.

## 1. Only watch

Set `SCREEN_CHECK=log` in `.env` and restart. The log should say `Screen check is log`.

- [ ] Ask NOVA for something that takes a few clicks, such as "ask Codex to open Notepad and turn on word wrap". It works as before and asks for nothing new.
- [ ] In `pc-agent`, run `.venv\Scripts\python -m voice_pc_agent.screen_check`. It lists the app and the clicks.
- [ ] The names look right: Outlook and WhatsApp are listed as themselves, not as `msedgewebview2.exe`.
- [ ] Click a few things in Windows Settings through NOVA. They are listed with a name, not as "couldn't read the screen".
- [ ] No clicks are listed as "couldn't read the screen". If most are, stop here and send me the lines about the screen in `agent-error.log`.

Leave it on `log` for a few days of normal use, then run that command again. Look at Chrome, WhatsApp, Outlook, Word and File Explorer. Many "no name" or "couldn't tell" lines for an app mean `on` would ask too often there.

## 2. Ask

Set `SCREEN_CHECK=on` and restart. Use a chat with yourself or a test address.

- [ ] Ask NOVA to message yourself by clicking Send. The phone shows `Click "Send" in "WhatsApp"?` or similar.
- [ ] Tap Deny: nothing is sent.
- [ ] Do it again, and before tapping Approve, switch to another window that covers the button. Then tap Approve: nothing is clicked, and NOVA looks at the screen again.
- [ ] Clicking into a text field and picking a list item don't ask.
- [ ] Typing a sentence in Notepad doesn't ask. Try Word and VS Code too, if you use them, and note which ones ask.
- [ ] In Gmail or Outlook, ask NOVA to click the date at the right of a message in the list. If a Delete button appears under the pointer, nothing is clicked.
- [ ] With display scaling above 100%, or on a second monitor, the name on the phone is still the button NOVA meant.
