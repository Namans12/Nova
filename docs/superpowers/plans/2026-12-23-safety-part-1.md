# Safety Part 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make phone approvals work from every channel, stop risky keys and secret-file reads, and add Stop and dry run.

**Architecture:** A new `CommandRunner` sits between every channel and the existing `Dispatcher`. It runs one command at a time and owns Stop. A small `RunControl` object, shared with the gate, says which command is running and whether the gate is open. Policy rules stay pure functions in `policy.py`.

**Tech Stack:** Python 3.11+, asyncio, FastMCP 3.x middleware, `unittest`, `psutil` (new), Win32 `RegisterHotKey` through `ctypes`.

**Spec:** `docs/superpowers/specs/2026-12-23-safety-and-memory-design.md`, sections 1.1, 1.2, 1.4 and 1.5.

## Global Constraints

- Phone approval 120 s; one tool call once approved 120 s; Pi's wait for the gate 300 s (`requestTimeoutMs: 300000`); a gated Pi run 150 s, not counting approval waits.
- `pi-mcp-extension` pinned to `1.5.0`.
- `STOP_HOTKEY` default `ctrl+alt+backspace`; `NOVA_DRY_RUN` default `false`.
- Stop phrases: exactly "stop", "cancel", "stop everything", "cancel everything" (optional "please" and end punctuation).
- Unknown tools, unreadable arguments and unconfirmed stops fail closed.
- No commits unless the owner asks. Run tests from `pc-agent` with `python -m unittest discover -s tests`.

## Review Focus

- A quick approval tap arriving before NOVA has finished publishing the request: it must count. (Task 1)
- An audit database created before this change: it must open and keep its rows. (Task 2)
- Stop when nothing is running: NOVA says "Nothing is running." and the next command works. (Task 3)
- Shortcuts written as a sequence, such as `tab+enter`, which Windows-MCP types as Tab then Enter: ask. (Task 4)
- A dry run of a saved recipe: the recipe must survive, not be deleted as failed. (Task 5)

---

### Task 1: Approvals and time limits

**Files:** Modify `voice_pc_agent/approvals.py`, `voice_pc_agent/config.py`, `.pi/mcp.json`, `.pi/settings.json`. Test `tests/test_approvals.py`.

**Produces:**
- `ApprovalManager.waiting -> bool`; `ApprovalManager.waited_total() -> float` (seconds spent waiting so far, including now); `ApprovalManager.deny_all(reason: str) -> int`
- `config.TOOL_CALL_LIMIT_SEC = 120.0`, `config.RUN_LIMIT_SEC = 150.0`, `config.time_limit_problem(workspace: Path, approval_sec: float) -> str | None`

- [ ] **Step 1: Failing tests.** `test_tap_during_publish_counts` (resolve inside `_publish`; outcome approved); `test_deny_all_ends_waits` (outcome `ApprovalOutcome(False, "stopped")`, `waiting` False); `test_waited_total_grows_only_while_waiting`; `test_time_limits`: 30000 ms gives a message, 300000 gives None, a missing `requestTimeoutMs` gives a message (the default is 30 s), a per-server override wins, a missing file gives None.
- [ ] **Step 2:** Run; expect failures on the missing names.
- [ ] **Step 3: Implement.** The rule is `approval_sec + TOOL_CALL_LIMIT_SEC < client limit`.
- [ ] **Step 4:** Run; expect pass.

### Task 2: Run control, gate checks and command IDs

**Files:** Create `voice_pc_agent/run_control.py`. Modify `voice_pc_agent/audit.py`, `voice_pc_agent/gate/middleware.py`, `voice_pc_agent/gate/server.py`. Test `tests/test_gate_control.py`.

**Consumes:** Task 1.

**Produces:**
- `Run(id: str, started: list[str])`; `RunControl.begin() -> Run`, `.end(run)`, `.current: Run | None`, `.allows(run) -> bool`, `.close(reason)`, `.open()`, `.closed_reason: str | None`
- `current_run: ContextVar[Run | None]`
- `AuditLog.record(..., command_id: str | None = None)`; `AuditRow.command_id`
- `build_gate(..., control: RunControl, dry_run: bool = False)`

- [ ] **Step 1: Failing tests**, calling a real FastMCP server through an in-memory client: `test_call_without_a_command_is_refused`; `test_closed_gate_refuses`; `test_approval_after_command_ended_does_not_run` (the tool body must not run); `test_slow_tool_is_cut_off` (limit patched to 0.2 s, returns an error); `test_audit_rows_carry_command_id`; `test_old_audit_database_opens`.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3: Implement.** Capture the run when a call arrives. Check it again inside `UpstreamSessionSerializer`, after its lock is held and just before `call_next`. The limit covers waiting for the lock plus the call. Add the audit column with `ALTER TABLE` if it is missing.
- [ ] **Step 4:** Run; expect pass.

### Task 3: One queue, Stop and message handling

**Files:** Create `voice_pc_agent/runner.py`, `voice_pc_agent/process_tree.py`, `voice_pc_agent/hotkey.py`. Modify `voice_pc_agent/dispatcher.py`, `__main__.py`, `wakeword.py`, `triggers.py`, `config.py`, `requirements.txt`, `.env.example`. Test `tests/test_runner.py`, `tests/test_relay.py`, `tests/test_process_tree.py`.

**Consumes:** Tasks 1 and 2.

**Produces:**
- `process_tree.kill_tree(pid: int, timeout: float = 5.0) -> bool`, True only when every process is confirmed gone
- `Dispatcher.process_stuck: bool` (set when a model process could not be confirmed gone); `Dispatcher.skips_queue(utterance) -> bool` (time and lock only)
- `CommandRunner(dispatcher, approvals, control)` with `handle(utterance, history=None, location=None, *, say_now=None) -> DispatchResult`, `stop() -> str`, `.audit`; `is_stop_request(utterance) -> bool`
- `hotkey.parse_hotkey(text) -> tuple[int, int]`; `hotkey.StopHotkey(text, callback)` with `start()` and `stop()`

- [ ] **Step 1: Failing tests.**
  - Runner: commands never overlap and keep their order; time and lock run while another command waits; a command arriving during an approval wait calls `say_now("I'm waiting for your approval on your phone. I'll do this next.")`; Stop during a command returns "Stopped." and the command's result has empty speech; Stop during an approval denies it; Stop clears waiting commands; Stop names what was started ("Stopped. Spotify may still be running."); Stop with nothing running returns "Nothing is running."; a kill that can't be confirmed closes the gate and later commands return "NOVA needs a restart before it can do anything else."; a crash in one command does not block the next.
  - Relay: an approval arriving on the socket mid-command is approved (the bug in the spec); "stop" is handled mid-command; answers are spoken one at a time.
  - Process tree: a real parent and child process are both gone.
  - Dispatcher: a run is not timed out while waiting for approval, and is once the wait ends and the limit passes; `read,grep,find,ls` are not offered with the gate on.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3: Implement.** The queue is an `asyncio.Lock`, which is first come, first served; do not `await` anything before acquiring it. Stop order: close the gate, drop waiting commands, deny approvals, kill the process tree, cancel the task, reopen the gate only if the kill was confirmed.
- [ ] **Step 4:** Run; expect pass. The existing Ollama-dependent test gets a fake reachability check.

### Task 4: Keys, line breaks and secret files

**Files:** Modify `voice_pc_agent/policy.py`. Test `tests/test_policy_rules.py`.

**Produces:** no new names; `PolicyEngine.evaluate` results change.

- [ ] **Step 1: Failing table tests.**
  - Ask: `enter`, `Return`, `ctrl+enter`, `enter+control`, `tab+enter`, `alt+s`, `shift+del`, `alt+f4`, `win+r`, `r+windows`, a combination containing a brace; `Type` with `"hi\n"`; `MultiEdit` with a line break in `locs`, in `labels`, and as a JSON string; `MultiEdit` with unreadable JSON.
  - Allow: `ctrl+c`, `shift+enter`, `alt+tab`, `delete`; `Type` `"hi"`; a read of `notes.txt`, `.env.example` or `environment.md`.
  - Deny: reads, writes, moves and searches on `C:\x\.env`, `C:/x/.ENV`, `C:\x\.env.`, `C:\x\.env::$DATA`, `C:\x\y\..\.env`, `.deploy.env`, `.dev.vars`, `auth.json`, `server.pem`, `.ssh\config`, Chrome `Login Data`; one secret path among several; `start_search` with `includeHidden` as `True` or `"true"`.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3: Implement.** Rules may only tighten a tier. Normalise with `ntpath.normpath`.
- [ ] **Step 4:** Run; expect pass.

### Task 5: Dry run

**Files:** Modify `voice_pc_agent/policy.py`, `gate/middleware.py`, `dispatcher.py`, `config.py`, `.env.example`. Test `tests/test_dry_run.py`.

**Produces:** `policy.is_read_only(action: str, arguments: dict | None) -> bool`

- [ ] **Step 1: Failing tests:** every read-only tool is a known tool; `FileSystem` read is read-only and write is not; `Click`, `launch_app` and `cogmem_remember` are not; the gate returns "Dry run: would have ..." without running the tool or asking for approval, and records outcome `dry_run`; denied tools are still denied; "open Chrome" launches nothing; a saved recipe survives a dry run.
- [ ] **Step 2:** Run; expect failures.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** Run the whole suite; expect pass.

### Task 6: Documents and Windows checklist

**Files:** Modify `SECURITY.md`, `README.md`, `logs.md`. Create `docs/windows-checklist-part-1.md`.

- [ ] **Step 1:** Update what the new rules change, including the note on Enter.
- [ ] **Step 2:** Write the checklist: extension version, tap after 40 s from Alexa and from the wake word, stop hotkey, "Alexa, ask nova assistant to stop everything", no `node.exe` left after Stop, dry run, `.env` read refused.
