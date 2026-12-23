from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
import unittest
from pathlib import Path

from fastmcp import Client, FastMCP

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_approvals import make_manager  # noqa: E402
from tests.test_screen_check import spot  # noqa: E402
from voice_pc_agent.audit import AuditLog  # noqa: E402
from voice_pc_agent.gate.middleware import PolicyGateMiddleware, UpstreamSessionSerializer  # noqa: E402
from voice_pc_agent.policy import PolicyEngine  # noqa: E402
from voice_pc_agent.run_control import RunControl  # noqa: E402
from voice_pc_agent.screen_check import ScreenCheck, report  # noqa: E402

SEND, COMPOSE = spot(("Button", "Send")), spot(("Button", "Compose"))


class ScreenGateTests(unittest.IsolatedAsyncioTestCase):
    def gate(self, mode: str, *, dry_run: bool = False) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.under = COMPOSE
        self.looks = 0
        self.asked: list[str] = []
        self.clicked: list[list[int]] = []
        self.after_click = lambda: None

        self.look_delay = 0.0
        self.on_last_look = lambda: None

        async def look(x: int, y: int, *, settle: bool = False):
            self.looks += 1
            await asyncio.sleep(self.look_delay)
            if settle:
                self.on_last_look()
            return self.under

        async def publish(request_id: str, description: str) -> None:
            self.asked.append(description)

        self.approvals = make_manager(publish=publish)
        self.audit_path = Path(directory.name) / "audit.sqlite3"
        self.audit = AuditLog(self.audit_path)
        self.control = control = RunControl()
        control.begin()
        self.server = FastMCP("gate")
        self.screen = ScreenCheck(mode, look)

        @self.server.tool(name="windows-mcp_Click")
        async def click(loc: list[int] | str | None = None, label: int | None = None, clicks: int = 1) -> str:
            await asyncio.sleep(0.05)
            self.clicked.append(loc)
            self.after_click()
            return "clicked"

        @self.server.tool(name="windows-mcp_Type")
        async def type_text(text: str, loc: list[int], press_enter: bool = False) -> str:
            self.clicked.append(loc)
            return "typed"

        @self.server.tool(name="windows-mcp_Shortcut")
        async def shortcut(shortcut: str) -> str:
            self.clicked.append(shortcut)
            return "pressed"

        self.server.add_middleware(PolicyGateMiddleware(
            PolicyEngine(), self.audit, self.approvals, control, dry_run=dry_run, screen=self.screen,
        ))
        self.server.add_middleware(UpstreamSessionSerializer(control))

    async def call(self, tool: str = "Click", **arguments):
        async with Client(self.server) as client:
            return await client.call_tool(f"windows-mcp_{tool}", arguments or {"loc": [1, 1]}, raise_on_error=False)

    async def waiting_call(self, tool: str = "Click", **arguments) -> asyncio.Task:
        task = asyncio.create_task(self.call(tool, **arguments))
        async with asyncio.timeout(3):
            while not self.asked:
                await asyncio.sleep(0.01)
        return task

    def tap(self, approved: bool = True) -> None:
        self.approvals.resolve(next(iter(self.approvals._pending)), approved)

    async def row(self):
        return (await self.audit.recent())[0]

    async def test_risky_click_asks_in_plain_words_and_runs_once_approved(self) -> None:
        self.gate("on")
        self.under = SEND
        call = await self.waiting_call()
        self.assertEqual((self.asked, self.clicked), (['Click "Send" in "WhatsApp"?'], []))
        self.tap()
        self.assertFalse((await call).is_error)
        self.assertEqual(self.clicked, [[1, 1]])
        row = await self.row()
        self.assertEqual((row.decision, row.tier, row.outcome), ("ask", 1, "approved"))

    async def test_denied_click_does_not_happen(self) -> None:
        self.gate("on")
        self.under = SEND
        call = await self.waiting_call()
        self.tap(False)
        self.assertTrue((await call).is_error)
        self.assertEqual(self.clicked, [])

    async def test_screen_changed_while_waiting(self) -> None:
        self.gate("on")
        self.under = SEND
        call = await self.waiting_call()
        self.under = spot(("Button", "Delete chat"))
        self.tap()
        result = await call
        self.assertTrue(result.is_error)
        self.assertIn("look at the screen again", result.content[0].text.lower())
        self.assertEqual(self.clicked, [])
        self.assertEqual((await self.row()).outcome, "screen_changed")

    async def test_ordinary_click_is_free(self) -> None:
        self.gate("on")
        self.assertFalse((await self.call()).is_error)
        self.assertEqual((self.asked, self.clicked), ([], [[1, 1]]))

    async def test_a_click_that_lands_somewhere_new_is_refused(self) -> None:
        self.gate("on")

        def dialog_opens() -> None:
            self.under = SEND

        self.after_click = dialog_opens
        results = await asyncio.gather(self.call(), self.call())
        self.assertEqual(sorted(result.is_error for result in results), [False, True])
        self.assertEqual(len(self.clicked), 1)
        self.assertEqual(self.asked, [])

    async def test_enter_keeps_asking_and_is_readable(self) -> None:
        self.gate("on")
        self.under = spot(("Edit", "Message"))
        call = await self.waiting_call("Type", text="hi", loc=[1, 1], press_enter=True)
        self.assertEqual(self.asked, ['Type "hi" in "Message" in "WhatsApp" and press Enter?'])
        self.tap()
        self.assertFalse((await call).is_error)

    async def test_label_is_refused(self) -> None:
        self.gate("on")
        self.assertTrue((await self.call(label=3)).is_error)
        self.assertEqual((self.clicked, (await self.row()).outcome), ([], "denied"))

    async def test_log_only_leaves_a_note(self) -> None:
        self.gate("log")
        self.under = SEND
        self.assertFalse((await self.call()).is_error)
        self.assertFalse((await self.call(label=3)).is_error)
        self.assertEqual((self.asked, len(self.clicked), self.looks), ([], 2, 1))
        rows = await self.audit.recent()
        self.assertEqual([row.decision for row in rows], ["allow", "allow"])
        self.assertIn("Send", rows[1].reason)

    async def test_calls_sent_together_keep_their_order(self) -> None:
        for mode in ("off", "log", "on"):
            self.gate(mode)
            self.look_delay = 0.1
            first = asyncio.create_task(self.call())
            await asyncio.sleep(0.03)
            await asyncio.gather(first, self.call("Shortcut", shortcut="ctrl+v"))
            self.assertEqual(self.clicked, [[1, 1], "ctrl+v"], mode)

    async def test_waiting_for_a_tap_does_not_hold_up_other_calls(self) -> None:
        self.gate("on")
        self.under = SEND
        call = await self.waiting_call()
        async with asyncio.timeout(1):
            await self.call("Shortcut", shortcut="ctrl+v")
        self.tap()
        await call
        self.assertEqual(self.clicked, ["ctrl+v", [1, 1]])

    async def test_a_call_that_never_runs_does_not_hold_up_the_next(self) -> None:
        for dry_run, arguments in ((False, {"label": 3}), (True, {"loc": [1, 1]})):
            self.gate("on", dry_run=dry_run)
            async with asyncio.timeout(2):
                await self.call(**arguments)
                await self.call()
            self.assertEqual(self.clicked, [] if dry_run else [[1, 1]])

    async def test_stop_during_the_last_look(self) -> None:
        self.gate("on")
        self.on_last_look = lambda: self.control.close("stopping")
        self.assertTrue((await self.call()).is_error)
        self.assertEqual((self.clicked, (await self.row()).outcome), ([], "not_run"))

    async def test_a_broken_check_only_matters_when_on(self) -> None:
        for mode, clicks in (("log", 1), ("on", 0)):
            self.gate(mode)

            async def broken(*args, **kwargs):
                raise RuntimeError("bug")

            self.screen._look = broken
            with self.assertLogs(level="ERROR") if mode == "log" else contextlib.nullcontext():
                await self.call()
            self.assertEqual(len(self.clicked), clicks, mode)

    async def test_off_never_looks(self) -> None:
        self.gate("off")
        self.under = SEND
        self.assertFalse((await self.call(label=3)).is_error)
        self.assertEqual((self.looks, self.asked), (0, []))
        self.assertNotIn("screen check", (await self.row()).reason)

    async def test_dry_run_describes_the_click(self) -> None:
        self.gate("on", dry_run=True)
        self.under = SEND
        self.assertIn('asked for approval: Click "Send"', (await self.call()).content[0].text)
        self.assertEqual((self.clicked, self.asked), ([], []))

    async def test_report_counts_by_app(self) -> None:
        self.gate("log")
        await self.call()
        self.under = SEND
        await self.call()
        await self.call()
        await self.call(label=3)
        text = report(await self.audit.recent(100))
        self.assertIn("app.exe: 3 checked, 2 would have asked", text)
        self.assertIn('2 x "Send"', text)
        self.assertIn("1 used a label", text)
        self.assertIn("No clicks have been checked", report([]))


if __name__ == "__main__":
    unittest.main()
