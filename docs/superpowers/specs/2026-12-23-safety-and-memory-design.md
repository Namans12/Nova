# NOVA safety and memory: design

Status: draft for the owner's approval. No code has been written.

## Why

NOVA should understand requests, do them on the Windows PC, and remember, using local models where they are good enough. Later steps give it more freedom: a task tracker, then a loop that reads the screen and acts. Before that, two things have to be solid:

- **Safety:** NOVA asks before anything that can't be undone, the approval actually works, and it can be stopped.
- **Memory:** NOVA remembers what it is told and uses it without being asked to.

### What you would notice

| You say or do | Today | After |
|---|---|---|
| Through Alexa: a request that needs phone approval | Times out even if you tap Approve | Runs when you tap Approve |
| "Message Sam that I'm late" (click check on) | Can click Send without asking | Phone shows: Click "Send" in "WhatsApp"? |
| Ctrl+Alt+Backspace, or "Alexa, ask nova assistant to stop everything" | Nothing | The current command ends and its pending approvals are denied |
| "Remember that I live in Delhi" | Can be silently dropped | Saved, and NOVA says so |
| "What's the weather at home?" next week (automatic memory on) | Uses memory only if the model thinks to look | The Delhi note is given to the model |
| "Forget that I live in Delhi" | Not possible | Forgotten, and NOVA says which note |

## What is wrong today

Reproduced by running NOVA's own code on a Mac, with Windows-only and audio modules stubbed:

1. **Phone approvals can't work for Alexa commands.** `__main__.py` reads the relay socket one message at a time and waits for each command to finish. The approval arrives on that same socket, so it is read only after the wait has timed out. With a 3 s timeout and a tap after 0.2 s, the result was `timeout`, followed by "unknown or already-resolved request".
2. **These run without asking:** clicking any button; the shortcuts `enter`, `ctrl+enter`, `shift+delete` and `alt+f4`; `Type` or `MultiEdit` text containing a line break (Windows-MCP turns it into Enter); reading a `.env` file.
3. **`remember` drops facts.** "I live in Delhi now" and "My book is due on Friday" were not stored: the offline scorer looks for `"hi "` and `"ok "` anywhere in the text. "Can you remember that my car is parked on level 3" was dropped as a question.
4. **`consolidate` always crashes.** The tool has the same name as the function it calls, so it calls itself.

Found by reading, not run:

5. **Every approval has a hidden 30 s limit.** `.pi/mcp.json` sets `requestTimeoutMs: 30000`. `pi-mcp-extension` 1.5.0, the version `logs.md` records as installed, applies it as a fixed limit per call, while NOVA waits 120 s for the tap. A later tap fails on every channel, and the action could still run after the model was told it failed.
6. Pi's own `read,grep,find,ls` tools are enabled alongside the gate, so they skip policy and audit.
7. On Windows, Pi starts through `pi.CMD`. `process.kill()` ends the wrapper and can leave the real process running.
8. When Ollama is down, notes get a stand-in vector stored beside real ones. Comparing the two is meaningless.

## Goals

- An approval tapped within the time limit works from every channel.
- One approval at the moment of consequence, not one per click.
- Stop works while a command is running or waiting for approval.
- Anything the owner explicitly asks NOVA to remember is stored, or NOVA says why not.
- Relevant notes reach the model on every model request, adding at most 1.5 s.

## Not in this step

The task tracker, the screen-reading loop, new models, stopping by wake word, and repository history clean-up (needs a separate yes, because it means a force-push).

**This would be a failure if** it brings back the approval flood, slows the instant commands, or saves things the owner would not expect.

## Approaches

1. **Build Freefall's ideas into NOVA's gate (chosen).** Every tool call already passes through it, so there is one place to check, log and stop. Costs: we write and maintain the screen check.
2. **Run Freefall beside NOVA.** Less to write, but its Windows client refuses every action that needs confirmation and has no full mouse and keyboard mode.
3. **Fork Freefall and add NOVA's voice and memory.** The best screen control, but the most rework, and it drops a setup that already works.

The owner chose to stay on Windows, which rules out 2 for now. Approach 1 was the recommendation that went with it.

## Part 1: safety

### 1.1 Approvals and stop get through

**Messages.** The relay loop handles `approval_decision` and stop messages immediately. A dropped connection does not cancel a running command.

**One queue for every channel.** Alexa, wake word, webhooks and schedules share one queue with one worker, because they share one mouse and keyboard. Today they can overlap. Telling the time and locking the PC skip the queue. If a command arrives while another waits for a tap, NOVA says at once that it is waiting for approval. Every audit row carries its command's ID.

**Time limits.** These have to nest, so the gate always answers before its caller gives up:

| Limit | Today | After |
|---|---|---|
| Phone approval | 120 s | 120 s |
| One tool call, once approved | none in the gate | 120 s, set by the gate |
| Pi's wait for the gate | 30 s | 300 s |
| A whole Pi run | 150 s, including approval waits | 150 s, not counting approval waits |

NOVA refuses to start the gate if the configured limits don't nest. `pi-mcp-extension` is pinned to 1.5.0, since it is unpinned today and later versions treat this limit differently.

**No late actions.** When a command ends for any reason, its pending approvals are denied. After a tap, the gate checks the command is still running before it acts.

### 1.2 Keys, line breaks and secret files

These are plain policy rules, always on.

- **Ask:** `enter`, `ctrl+enter`, `alt+s` (Outlook's Send), `shift+delete`, `alt+f4`, plus today's list. Key order and aliases (`return`, `control`, `del`) don't matter.
- **Ask:** `Type` or `MultiEdit` text containing a line break, the same as `press_enter`.
- **Deny:** any file tool whose path is a secret file: `.env` and `.env.*` (not `.env.example`), `.dev.vars*`, `.secrets.json`, `auth.json`, `echo-login-data.json`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, anything in `.ssh`, and browser password and cookie stores. Paths are normalised first (case, slashes, `..`, trailing dots and spaces, `::$DATA`).
- **Deny:** `start_search` with `includeHidden`.
- Pi's own `read,grep,find,ls` are no longer offered when the gate is on. The gate has equivalents.

### 1.3 Check what is under a click

Before `Click`, `Type`, `MultiSelect` or `MultiEdit`, the gate asks Windows' accessibility service what is at that point, and climbs to the nearest button, link or menu item (a click often lands on the text inside a button).

| What is there | Result |
|---|---|
| Button, link or menu item with a risky word | Ask |
| "OK", "Yes" or "Continue" in a window whose title has a risky word | Ask |
| Group or custom control whose name is three words or fewer and has a risky word | Ask |
| Button with no name, or only an unnamed container or a whole page | Ask |
| The lookup fails or takes over 0.5 s | Ask |
| Anything else, such as a text field, list item, or an email titled "Send me the file" | Allow |

Risky words, matched as whole words: send, submit, post, publish, delete, remove, erase, empty, discard, uninstall, install, pay, buy, purchase, order, checkout, transfer, confirm, allow, accept, agree. The list is adapted from Freefall (MIT), so its copyright notice goes in the file.

- **After approval, look again.** If the control changed while waiting, refuse and tell the model to look at the screen again.
- **`label` arguments are refused** with a message to use `loc`. The gate can't tell what a label number points to, and the UI tree already lists coordinates.
- **Readable approvals:** `Click "Send" in "WhatsApp"?` instead of raw arguments.

This changes an earlier decision. `SECURITY.md` records that click-to-send without asking was accepted to end the approval flood. This keeps ordinary clicks free and asks only at the risky one.

`SCREEN_CHECK` has three settings: `off` (default), `log` (never asks, only records what it would have asked) and `on`. Run `log` for a few days before `on`: some apps, Chrome especially, may not name their buttons reliably, and each unreadable click would ask. The log shows how many requests that would have added and in which apps, so the owner can decide whether it is ready.

### 1.4 Stop

Triggered by a hotkey (`STOP_HOTKEY`, default `ctrl+alt+backspace`) or by a relayed command that is exactly "stop", "cancel", "stop everything" or "cancel everything".

Stop denies pending approvals, clears the queue, ends the whole Pi process tree, and says "Stopped." The gate refuses every tool call until that process tree is confirmed gone. If it can't be confirmed, the gate stays closed and NOVA says it needs a restart.

Stop does not close apps or programs the command already started, and a tool call already under way may finish. If the command started something, NOVA says so: "Stopped. The build may still be running."

A bare "Alexa, stop" only ends the Alexa session, because the Worker answers it without contacting the PC. Changing that needs a Worker deploy and a rebuild in the Alexa console, so it is not in this step.

### 1.5 Dry run

With `NOVA_DRY_RUN=true`, tools on an explicit read-only list run normally. Everything else returns "Dry run: would have ..." and is recorded in the audit log. This also covers the instant commands, which don't go through the gate.

## Part 2: memory

Explicit requests ("remember", "what do you remember", "forget", "remember how you did that") and the repairs in 2.4 are always on. Automatic lookup (2.1) and automatic notes (in 2.2) are behind `ENABLE_AUTO_MEMORY`, default `false`.

### 2.1 Look up before every model request

The dispatcher searches memory and adds up to 5 notes (800 characters in total) after the request, each with its date. They are labelled as background notes, not instructions. The lookup goes through the gate, so it is audited. If it takes over 1.5 s or fails, the request continues without it. Instant commands skip it.

Only notes above a similarity cut-off are used, so `recall` must also return plain similarity: its current score mixes in age and importance, and an unrelated question scored 1.23 against 1.70 for a relevant one. The cut-off is set on the PC with the real embedding model, using about 20 question-and-note pairs.

### 2.2 What gets saved

- **"Remember that ..."**, including "can you remember that ...": always saved, bypassing the scorer, and confirmed aloud. Handled without a model.
- **After a model request that changed something:** one line with the owner's request, the actions taken and the date. NOVA's answer is left out, because it may repeat text from a web page or file. "Changed something" means at least one completed call to a tool that is not on the read-only list in 1.5. These notes expire after 90 days.
- **By the model:** nothing. `cogmem_remember` is no longer offered to it, so a web page can't talk the model into saving something. The cost is that "book it, and remember I like aisle seats" isn't saved as its own fact; it has to be a separate request.
- **Not saved automatically:** questions, web searches, file listings, instant commands, location, and anything from a web page or file.
- **Refused:** text that looks like a password, token or card number. NOVA says it doesn't store those.

If a new note conflicts with an old one, both are kept and the model sees the dates. cogmem can replace old notes, but its offline check would treat "meeting with Sam at 3" and "meeting with Raj at 5" as a conflict.

### 2.3 Ask and forget

- "What do you remember about ..." reads back the closest notes.
- "Forget that ..." hides the closest note and says which one. It is marked forgotten, not erased. If nothing passes the cut-off, NOVA says so and changes nothing.

### 2.4 Repairs

- **Vectors:** when Ollama is down, save the note without a vector, find notes by matching words, and add vectors once Ollama is back. Existing stand-in vectors can be recognised (every value after the first 256 is zero) and are replaced the same way. The database file is copied first.
- **`consolidate`:** fix the crash, but stop offering the tool. Its offline summary joins notes, cuts them at 400 characters and archives the originals. It returns when a local model writes the summaries.

### 2.5 Skills

After a multi-step request, "remember how you did that" saves the steps to cogmem's skill library under that request. A similar request later gives them to the model as a hint. NOVA never replays them on its own, and every step still passes the gate.

- Steps keep the tool and the control's name (`Click "Compose" in Gmail`), never typed text or coordinates. Clicks are therefore only saved when `SCREEN_CHECK` is `log` or `on`.
- Only the owner's say-so saves a skill. NOVA can't yet tell whether a task really worked; the screen loop in a later step can.

## Delivery

Three changes, each usable alone, in this order:

1. Approvals and queue, key and file rules, stop, dry run (1.1, 1.2, 1.4, 1.5)
2. Click check (1.3)
3. Memory (Part 2)

**Tests on any machine:** each row in the tables above, each reproduced bug, approval arriving mid-command and after 30 s, an approval tapped after its command ended, two channels at once, stop during a command and during an approval, and memory with Ollama up, down and slow. The existing test that needs a live Ollama gets a fake one.

**Only the Windows PC can show:** the installed extension version, the hotkey, ending the Pi process tree, reading controls in real apps (Chrome, WhatsApp, Outlook, Explorer), and the similarity cut-off. Each change comes with a short checklist to run there.

## Known limits

- Risky words are English only, and an app can mislabel its buttons.
- A content search can still return a line from a secret file that isn't hidden, such as `auth.json`.
- Approval requests go through ntfy, so button and window names, and any message text awaiting approval, pass through that service, as tool arguments already do.

## Left to the builder

File layout, the accessibility library (`uiautomation` or `comtypes`), how the dispatcher reaches the memory tools through the gate, and the exact wording of spoken replies.
