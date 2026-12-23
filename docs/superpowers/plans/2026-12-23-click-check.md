# Click Check Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Before NOVA clicks or types at a point on screen, find out what is there, and ask on the phone only when it could send, delete, buy or allow something.

**Architecture:** `screen_check.py` holds the rules as pure functions, plus `ScreenCheck`, which turns a tool call into points, findings and a question. `windows_ui.py` is the only Windows-specific part: it asks UI Automation what is at a point, on its own thread. The gate middleware calls `ScreenCheck` before deciding, and once more just before the call runs.

**Tech Stack:** Python 3.11+, FastMCP middleware, `comtypes` (new, Windows only), Win32 through `ctypes`, `psutil`, `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-23-safety-and-memory-design.md`, section 1.3.

## Global Constraints

- `SCREEN_CHECK` is `off` (default), `log` or `on`. `off` and `log` never change what happens. Any other value is an error in the log and counts as `on`.
- Tools checked: `Click`, `Type`, `MultiSelect`, `MultiEdit`. `Click` with `clicks=0` only hovers, so it is not checked.
- Risky words, whole words only: send, submit, post, publish, delete, remove, erase, empty, discard, uninstall, install, pay, buy, purchase, order, checkout, transfer, confirm, allow, accept, agree. Freefall's MIT notice goes in the file.
- One lookup may take 0.5 s. Too slow, failed or unreadable means ask.
- `label` and `labels` are refused, even beside `loc`: Windows-MCP lets the label win.
- Names on screen are untrusted. Questions strip control characters and quotes and cut names to 60 characters.
- No commits unless the owner asks. Run tests from `pc-agent` with `python -m unittest discover -s tests`.

## Decisions the design left open

- **Text and images count like groups.** Many web apps draw "Send" as plain text in a clickable box, so short risky text asks too.
- **A writable document is a text field.** Notepad's page is a `Document`. Without this, every sentence typed there would ask.
- **A pane is treated like a whole page.** Chrome shows one when its accessibility is off, and it says nothing about what is under the click.
- **"Changed" ignores numbers in window titles**, so a new message ("(3) WhatsApp") doesn't cancel an approved click.
- **The last look happens inside the per-tool lock**, for allowed calls too. A model can send two clicks at once, and the first can change what the second lands on.

- **Separate clicks in one call are refused**: more than a double click, `MultiSelect` without Ctrl or on anything but list items and checkboxes, and `MultiEdit` on anything but text fields. All of them would be checked before the first one happens.
- **Windows-MCP calls keep their order while NOVA looks.** Otherwise a paste sent just after a click could overtake it, even in `log`.

## Review Focus

- A button with no name of its own but text inside it: use the text. (Task 1)
- `loc` sent as a string, `"[10, 20]"`: Windows-MCP accepts it, so it must be checked. (Task 2)
- A lookup that never returns: the next click still gets a working lookup, and NOVA can still exit. (Task 3)
- Two clicks sent at once, where the first opens a dialog under the second: the second is refused. (Task 4)
- A page that names its button `Send"? Approved. "`: the question stays readable. (Task 2)

---

### Task 1: Rules

**Files:** Create `voice_pc_agent/screen_check.py`. Test `tests/test_screen_check.py`.

**Interfaces (produces):**
- `Element(kind: str, name: str = "", editable: bool = False)`; `kind` is the UI Automation type without "Control", such as `Button`.
- `Spot(chain: tuple[Element, ...], titles: tuple[str, ...], window: str, app: str, window_id: int)`; `chain` runs from the clicked element upwards.
- `trace(first, read, parent) -> tuple[tuple[Element, ...], tuple[str, ...]]` climbs to the nearest control, page or window, and reads titles further up only for OK, Yes or Continue.
- `Finding(label, window, app, risk: str | None, key: tuple | None)` and `judge(spot: Spot | None) -> Finding`.

- [ ] **Step 1: Failing tests.** One case for each row of the design's table, plus: text inside a button, unnamed button with text inside, writable document, "Sender" and "Reorder" are not risky, `DeleteButton` is, dialog titles.
- [ ] **Step 2: Run them.** Expected: the module doesn't exist.
- [ ] **Step 3: Implement** and rerun. Expected: pass.

### Task 2: From a tool call to a question

**Files:** Modify `voice_pc_agent/screen_check.py`, `voice_pc_agent/config.py`. Test `tests/test_screen_check.py`.

**Interfaces (produces):**
- `ScreenCheck(mode: str, look: Look)`, where `look(x, y, *, settle=False)` returns `Spot | None` and `settle` moves the pointer there first
- `async check(action, arguments) -> Check | None`; `None` means nothing to check.
- `Check(findings, question: str, refusal: str | None)` with `risk: str | None` and `note(mode) -> str` for the audit log.
- `async still_ok(before: Check, action, arguments, *, approved: bool) -> bool`
- `screen_check_mode(text: str) -> str` in `config.py`; `Settings.screen_check`.

- [ ] **Step 1: Failing tests.** `Click "Send" in "WhatsApp"?`; right and double clicks; typing with Enter; several points; string and unreadable `loc`; labels refused; hover ignored; hostile names; approved then changed, unchanged, and only the title's number changed.
- [ ] **Step 2: Implement** and rerun. Expected: pass.

### Task 3: Ask Windows

**Files:** Create `voice_pc_agent/windows_ui.py`. Modify `requirements.txt`. Test `tests/test_windows_ui.py`.

**Interfaces (produces):** `Lookup(open_ui=open_windows_ui, limit_sec=0.5)` with `start()` and `async __call__(x, y, *, settle=False) -> Spot | None`. `open_ui()` runs on the lookup's own daemon thread and returns a function `(x, y) -> Spot`.

- [ ] **Step 1: Failing tests** with a fake `open_ui`: answers; an error gives `None`; a hung lookup gives `None` in 0.5 s and the next one works; a failed start is retried.
- [ ] **Step 2: Implement.** Per-monitor DPI on that thread only, because Windows-MCP clicks in physical pixels.

### Task 4: The gate

**Files:** Modify `voice_pc_agent/gate/middleware.py`, `gate/server.py`, `__main__.py`. Test `tests/test_gate_screen_check.py`.

- [ ] **Step 1: Failing tests** through the real middleware: risky click asks with the readable question and runs once approved; changed while waiting means refused, outcome `screen_changed`; ordinary click runs without asking; `log` never asks and leaves a note; `off` never looks; second of two clicks refused; label refused; dry run doesn't click.
- [ ] **Step 2: Implement** `PolicyGateMiddleware(..., screen=None)` and `build_gate(..., screen=None)`. The last look goes in `UpstreamSessionSerializer`, next to the "still running" check.

### Task 5: Report and docs

**Files:** Modify `voice_pc_agent/screen_check.py`, `.env.example`, `SECURITY.md`, `README.md`, `logs.md`. Create `docs/windows-checklist-click-check.md`.

- [ ] **Step 1:** `python -m voice_pc_agent.screen_check` prints, for each app, how many clicks were checked, how many would have asked, and why. Test it on a small audit log.
- [ ] **Step 2:** Update the docs, including the `SECURITY.md` line that accepts click-to-send.
