# Windows checklist: memory

Do the [part 1](windows-checklist-part-1.md) and [click check](windows-checklist-click-check.md) checklists first. This change builds on both.

## Set up

1. Stop NOVA and copy `pc-agent\cogmem-memory.sqlite` somewhere safe, if it exists. NOVA also makes its own copy before it changes old notes.
2. Get the `feature/memory` branch onto the PC and run `git submodule update --init pc-agent/cogmem-llm`.
3. In `pc-agent`, run `.venv\Scripts\python -m unittest discover -s tests`. All tests should pass.
4. Run `ollama pull nomic-embed-text`.
5. Check that `ENABLE_GATE=true` is in `.env`, then start NOVA.

## 1. Notes by voice

- [ ] "Alexa, ask nova assistant to remember that my car is on level 3." It says "I'll remember: my car is on level 3." If not, write down what the log shows it heard.
- [ ] "Alexa, ask nova assistant to tell me what you remember about my car." It reads the note back with today's date.
- [ ] Restart NOVA and ask again. The note is still there.
- [ ] "Alexa, ask nova assistant to forget that my car is on level 3." It says which note it forgot. Ask again: it has none.
- [ ] Save "the meeting with Raj is on Monday" and "the meeting is on Monday", then forget the second. It forgets the second, not the first.
- [ ] "Alexa, ask nova assistant to remember that my PIN is 1234." It refuses.
- [ ] With the wake word: "remember that ...", then "what do you remember about ...?"

## 2. With Ollama closed

- [ ] Quit Ollama, then save a note and ask for it using a word from the note. Both work, without a long wait.
- [ ] Start Ollama again. After a few minutes, ask for the note in different words. It is found.

## 3. Saved steps

Set `SCREEN_CHECK=log` first.

- [ ] Ask Codex for something that takes a few clicks. Then say "remember how you did that". It says how many steps it saved.
- [ ] Ask for something similar. It works, and doesn't blindly repeat the old text or names.

## 4. Automatic notes

- [ ] In `pc-agent`, run `.venv\Scripts\python -m voice_pc_agent.memory_check`. Put the line it prints in `.env`. If it finds fewer than 15 of the 21 notes, leave the next step off and send me the output.
- [ ] Set `ENABLE_AUTO_MEMORY=true` and restart.
- [ ] Save "I live in Delhi", then ask "what's the weather at home?" It uses Delhi.
- [ ] Ask something unrelated. The answer doesn't bring up your notes.
- [ ] Ask NOVA to do something, then "what do you remember about ..." that task. It has a note of what it did.
- [ ] Use it for a day. If answers get slower or bring up the wrong notes, set it back to `false` and tell me.
