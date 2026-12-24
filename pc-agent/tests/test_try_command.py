"""Typed requests for testing: the real NOVA parts, with a stand-in for the tools behind the gate."""
from __future__ import annotations

import io
import os
import socket
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client, FastMCP

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tests.test_relay  # noqa: E402, F401  (stands in for the audio packages)
from voice_pc_agent import try_command  # noqa: E402
from voice_pc_agent.dispatcher import Dispatcher  # noqa: E402
from voice_pc_agent.policy import GATE_UPSTREAM_TOOLS  # noqa: E402


class TryCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.enterContext(patch("voice_pc_agent.config.load_dotenv"))
        self.enterContext(patch.dict(os.environ, {
            "WORKER_WS_URL": "wss://x.example/connect", "PC_TOKEN": "x" * 24, "VOICE_WORKSPACE": str(folder),
            "ENABLE_GATE": "true", "ENABLE_PI_AGENT": "true", "GATE_PORT": str(self.port),
            "AUDIT_DB_PATH": str(folder / "audit.sqlite3"), "NTFY_TOPIC": "a-topic", "APPROVAL_TOKEN": "a" * 20,
        }))
        self.ran: list[str] = []
        self.asked: list[tuple[str, int]] = []
        case = self

        async def upstream(**kwargs) -> Client:
            windows, desktop = FastMCP("w"), FastMCP("d")

            @windows.tool
            def Snapshot() -> str:
                case.ran.append("Snapshot")
                return "a screen"

            @desktop.tool
            def write_file(path: str, content: str) -> str:
                case.ran.append("write_file")
                return "written"

            tools = FastMCP("all")
            tools.mount(windows, namespace="windows-mcp")
            tools.mount(desktop, namespace="desktop-commander")
            client = Client(tools)
            await client.__aenter__()
            return client

        async def model(self, request: str, history=None, **kwargs) -> str:
            case.asked.append((request, len(history or [])))
            async with Client(self.gate_url) as gate:
                await gate.call_tool("windows-mcp_Snapshot", {}, raise_on_error=False)
                await gate.call_tool("desktop-commander_write_file", {"path": "x", "content": "y"}, raise_on_error=False)
            return "Done \u2713"

        self.enterContext(patch("voice_pc_agent.__main__._connect_persistent_upstream_client", upstream))
        self.enterContext(patch.object(Dispatcher, "_ask_model", model))

    async def said(self, *requests: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = await try_command.main(list(requests))
        return code, output.getvalue()

    async def test_a_request_reaches_the_tools_and_nothing_is_approved(self) -> None:
        with patch("voice_pc_agent.approvals.ApprovalManager._publish") as sent:
            code, output = await self.said("write a poem", "and another")
        self.assertEqual(code, 0)
        self.assertEqual(self.ran, ["Snapshot", "Snapshot"])  # never write_file
        sent.assert_not_called()  # nobody's phone rings
        self.assertEqual(self.asked, [("write a poem", 0), ("and another", 1)])
        for text in ("write a poem", "Done \u2713", "windows-mcp_Snapshot", "desktop-commander_write_file", "denied_no_approval"):
            self.assertIn(text, output)
        self.assertNotIn("POST /mcp", output)

    async def test_it_leaves_a_running_nova_alone(self) -> None:
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", self.port))
            busy.listen()
            code, output = await self.said("write a poem")
        self.assertEqual((code, self.asked), (2, []))
        self.assertIn("Stop NOVA first", output)

    async def test_with_no_request_it_only_checks_the_tools(self) -> None:
        code, output = await self.said()
        self.assertEqual((code, self.asked, self.ran), (1, [], []))
        self.assertIn(f"Tools ready: 2 of {len(GATE_UPSTREAM_TOOLS)}", output)
        self.assertIn("windows-mcp_Click", output)  # some of this program's tools are there
        self.assertNotIn("windows-mcp_Snapshot", output)
        self.assertIn("cogmem: missing all of its tools", output)

    async def test_every_tool_is_there(self) -> None:
        with patch.object(try_command, "GATE_UPSTREAM_TOOLS", ("windows-mcp_Snapshot",)):
            code, output = await self.said()
        self.assertEqual(code, 0)
        self.assertNotIn("missing", output)

    async def test_it_needs_the_gate(self) -> None:
        with patch.dict(os.environ, {"ENABLE_GATE": "false"}):
            code, output = await self.said("write a poem")
        self.assertEqual(code, 2)
        self.assertIn("ENABLE_GATE", output)

    async def test_stop(self) -> None:
        async def endless(self, request: str, **kwargs) -> str:
            await try_command.asyncio.sleep(60)
            return "never"

        with patch.object(Dispatcher, "_ask_model", endless):
            code, output = await self.said("--stop-after", "0.3", "write a poem")
        self.assertEqual(code, 0)
        self.assertIn("Stopped.", output)
        self.assertNotIn("never", output)


if __name__ == "__main__":
    unittest.main()
