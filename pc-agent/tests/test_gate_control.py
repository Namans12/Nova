from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client, FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_approvals import make_manager  # noqa: E402
from voice_pc_agent.audit import AuditLog  # noqa: E402
from voice_pc_agent.gate.middleware import PolicyGateMiddleware, UpstreamSessionSerializer, _shorten  # noqa: E402
from voice_pc_agent.policy import PolicyEngine  # noqa: E402
from voice_pc_agent.run_control import RunControl  # noqa: E402


class GateHarness:
    """The gate's real middleware in front of fake upstream tools."""

    def __init__(self, directory: str, *, dry_run: bool = False) -> None:
        self.ran: list[str] = []
        self.control = RunControl()
        self.approvals = make_manager()
        self.audit = AuditLog(Path(directory) / "audit.sqlite3")
        self.server = FastMCP("gate")
        self.delay = 0.0

        @self.server.tool(name="nova-actions_get_time")
        async def get_time() -> str:
            await asyncio.sleep(self.delay)
            self.ran.append("get_time")
            return "noon"

        @self.server.tool(name="windows-mcp_Snapshot")
        async def snapshot() -> str:
            return "x" * 900 + "END"

        @self.server.tool(name="desktop-commander_start_process")
        async def start_process(command: str) -> str:
            self.ran.append("start_process")
            return "started"

        @self.server.tool(name="windows-mcp_PowerShell")
        async def powershell(command: str) -> str:
            self.ran.append("powershell")
            return "ran"

        @self.server.tool(name="desktop-commander_start_search")
        async def start_search(path: str, pattern: str, searchType: str = "files", filePattern: str = "") -> str:
            self.ran.append(filePattern)
            return "searched"

        self.server.add_middleware(PolicyGateMiddleware(
            PolicyEngine(), self.audit, self.approvals, self.control, dry_run=dry_run,
        ))
        self.server.add_middleware(UpstreamSessionSerializer(self.control))

    async def call(self, name: str, arguments: dict | None = None):
        async with Client(self.server) as client:
            return await client.call_tool(name, arguments or {}, raise_on_error=False)


class GateControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.gate = GateHarness(self._directory.name)

    async def test_a_result_too_long_for_the_model_is_cut_and_says_so(self) -> None:
        run = self.gate.control.begin()
        self.assertTrue((await self.gate.call("windows-mcp_Snapshot")).data.endswith("END"))
        run.result_limit = 950
        self.assertTrue((await self.gate.call("windows-mcp_Snapshot")).data.endswith("END"))
        run.result_limit = 500
        result = await self.gate.call("windows-mcp_Snapshot")
        for text in (result.data, "".join(part.text for part in result.content)):
            self.assertGreater(text.count("x"), 400)
            self.assertNotIn("END", text)
            self.assertIn("NOVA left out the rest", text)

    def test_cut_results_fit_however_they_are_counted(self) -> None:
        def text(value) -> ToolResult:
            return ToolResult(content=[TextContent(type="text", text=value)], structured_content={"result": value})
        for name, result in (
            ("quotes", text('{"a": "b\\\\"}\n' * 9000)), ("plain", text("x" * 90000)),
            ("hindi", text("न" * 50000)), ("half", text("x" * 45000 + '"' * 45000)),
            ("map", ToolResult(structured_content={f"key {i}": i for i in range(9000)})),
            ("rows", ToolResult(structured_content={"count": 9000, "rows": [{"id": i, "ok": True} for i in range(9000)], "last": "z"})),
        ):
            with self.subTest(name):
                cut = _shorten(result, 45_000)
                sizes = [len(json.dumps(form, ensure_ascii=False)) for form in ([part.text for part in cut.content], cut.structured_content)]
                self.assertLess(max(sizes), 46_000)
                self.assertGreater(max(sizes), 30_000)
                self.assertIn("NOVA left out the rest", cut.content[-1].text)
                small = _shorten(result, 9_000, in_bytes=True)
                self.assertLess(max(len(json.dumps(form, ensure_ascii=False).encode()) for form in ([part.text for part in small.content], small.structured_content)), 9_600)
                if name == "rows":
                    self.assertEqual(set(cut.structured_content), {"count", "rows", "last"})  # its schema may need them

    async def test_call_during_a_command_runs(self) -> None:
        self.gate.control.begin()
        result = await self.gate.call("nova-actions_get_time")
        self.assertFalse(result.is_error)
        self.assertEqual(self.gate.ran, ["get_time"])

    async def test_call_without_a_command_is_refused(self) -> None:
        result = await self.gate.call("nova-actions_get_time")
        self.assertTrue(result.is_error)
        self.assertEqual(self.gate.ran, [])

    async def test_closed_gate_refuses(self) -> None:
        self.gate.control.begin()
        self.gate.control.close("stopping")
        self.assertTrue((await self.gate.call("nova-actions_get_time")).is_error)
        self.assertEqual(self.gate.ran, [])

    async def test_approved_call_runs(self) -> None:
        self.gate.control.begin()
        call = asyncio.create_task(self.gate.call("desktop-commander_start_process", {"command": "build"}))
        await self.wait_for_approval()
        self.gate.approvals.resolve(next(iter(self.gate.approvals._pending)), True)
        self.assertFalse((await call).is_error)
        self.assertEqual(self.gate.ran, ["start_process"])

    async def test_approval_after_command_ended_does_not_run(self) -> None:
        run = self.gate.control.begin()
        call = asyncio.create_task(self.gate.call("desktop-commander_start_process", {"command": "build"}))
        await self.wait_for_approval()
        self.gate.control.end(run)
        self.gate.control.begin()  # a later command must not inherit the tap
        self.gate.approvals.resolve(next(iter(self.gate.approvals._pending)), True)
        self.assertTrue((await call).is_error)
        self.assertEqual(self.gate.ran, [])
        self.assertEqual((await self.gate.audit.recent())[0].outcome, "approved_but_not_run")

    async def test_no_approval_is_requested_once_the_command_ended(self) -> None:
        run = self.gate.control.begin()
        record = self.gate.audit.record

        async def ends_meanwhile(**kwargs):
            self.gate.control.end(run)
            return await record(**kwargs)

        async def request(description: str):
            raise AssertionError("asked for approval for a command that has ended")

        self.gate.audit.record = ends_meanwhile
        self.gate.approvals.request = request
        self.assertTrue((await self.gate.call("desktop-commander_start_process", {"command": "x"})).is_error)
        self.assertEqual(self.gate.ran, [])
        self.assertEqual((await self.gate.audit.recent())[0].outcome, "not_run")

    async def test_content_search_reaches_the_tool_without_secret_files(self) -> None:
        self.gate.control.begin()
        await self.gate.call("desktop-commander_start_search", {
            "path": "C:\\x", "pattern": "TOKEN", "searchType": "content", "filePattern": ".env",
        })
        self.assertTrue(self.gate.ran[0].startswith(".env|!"), self.gate.ran)

    async def test_slow_tool_is_cut_off(self) -> None:
        self.gate.control.begin()
        self.gate.delay = 2.0
        with patch("voice_pc_agent.gate.middleware.TOOL_CALL_LIMIT_SEC", 0.2):
            result = await self.gate.call("nova-actions_get_time")
        self.assertTrue(result.is_error)
        self.assertEqual(self.gate.ran, [])
        self.assertEqual((await self.gate.audit.recent())[0].outcome, "failed")

    async def test_audit_rows_carry_command_id(self) -> None:
        run = self.gate.control.begin()
        await self.gate.call("nova-actions_get_time")
        self.assertEqual((await self.gate.audit.recent())[0].command_id, run.id)

    async def test_started_programs_are_noted(self) -> None:
        run = self.gate.control.begin()
        call = asyncio.create_task(self.gate.call("desktop-commander_start_process", {"command": "build"}))
        await self.wait_for_approval()
        self.gate.approvals.resolve(next(iter(self.gate.approvals._pending)), True)
        await call
        self.assertEqual(run.started, ["a program I started"])

    async def wait_for_approval(self) -> None:
        async with asyncio.timeout(3):
            while not self.gate.approvals.waiting:
                await asyncio.sleep(0.01)


class AuditUpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_audit_database_opens(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.sqlite3"
            connection = sqlite3.connect(path)
            connection.execute(
                "CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, utterance TEXT, "
                "action TEXT NOT NULL, tier INTEGER NOT NULL, decision TEXT NOT NULL, reason TEXT, "
                "outcome TEXT, created_at TEXT NOT NULL, resolved_at TEXT)"
            )
            connection.execute(
                "INSERT INTO audit_log (utterance, action, tier, decision, reason, created_at) "
                "VALUES ('old', 'x', 0, 'allow', 'r', 'then')"
            )
            connection.commit()
            connection.close()

            AuditLog(path)
            audit = AuditLog(path)  # opening twice must not try to add the column twice
            await audit.record(utterance="new", action="x", tier=0, decision="allow", reason="r", command_id="c1")
            rows = await audit.recent()
            self.assertEqual([(row.utterance, row.command_id) for row in rows], [("new", "c1"), ("old", None)])


if __name__ == "__main__":
    unittest.main()
