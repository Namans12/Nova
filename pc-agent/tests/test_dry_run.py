from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_approvals import make_manager  # noqa: E402
from tests.test_gate_control import GateHarness  # noqa: E402
from voice_pc_agent.audit import AuditLog  # noqa: E402
from voice_pc_agent.command_recipes import CommandRecipeStore  # noqa: E402
from voice_pc_agent.dispatcher import Dispatcher  # noqa: E402
from voice_pc_agent.policy import DO_STEPS, GATE_UPSTREAM_TOOLS, READ_ONLY_TOOLS, PolicyEngine, is_read_only  # noqa: E402


class ReadOnlyTests(unittest.TestCase):
    def test_read_only_list_names_real_tools(self) -> None:
        self.assertEqual(READ_ONLY_TOOLS - set(GATE_UPSTREAM_TOOLS), {DO_STEPS})

    def test_classification(self) -> None:
        for action, arguments in (
            ("windows-mcp_Snapshot", {}), ("desktop-commander_read_file", {"path": "x"}), ("cogmem_recall", {}),
            ("nova-actions_get_time", {}), ("windows-mcp_FileSystem", {"mode": "read"}),
            ("windows-mcp_Clipboard", {"mode": "get"}), ("windows-mcp_Process", {"mode": "list"}),
        ):
            self.assertTrue(is_read_only(action, arguments), (action, arguments))
        for action, arguments in (
            ("windows-mcp_Click", {}), ("nova-actions_launch_app", {"name": "chrome"}), ("cogmem_remember", {}),
            ("windows-mcp_FileSystem", {"mode": "write"}), ("windows-mcp_FileSystem", {}),
            ("windows-mcp_Clipboard", {"mode": "set"}), ("windows-mcp_Clipboard", None),
            ("nova-triggers_create_schedule_trigger", {}), ("made-up_tool", {}),
        ):
            self.assertFalse(is_read_only(action, arguments), (action, arguments))


class DryRunTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.directory = Path(self._directory.name)

    async def test_gate_runs_reads_and_only_describes_the_rest(self) -> None:
        gate = GateHarness(self._directory.name, dry_run=True)
        gate.control.begin()
        self.assertFalse((await gate.call("nova-actions_get_time")).is_error)
        result = await gate.call("desktop-commander_start_process", {"command": "build"})
        self.assertTrue(result.content[0].text.startswith("Dry run: would have "), result.content[0].text)
        self.assertFalse(gate.approvals.waiting)
        self.assertEqual(gate.ran, ["get_time"])
        self.assertEqual((await gate.audit.recent())[0].outcome, "dry_run")

    async def test_denied_tools_are_still_denied(self) -> None:
        gate = GateHarness(self._directory.name, dry_run=True)
        gate.control.begin()
        self.assertTrue((await gate.call("windows-mcp_PowerShell", {"command": "x"})).is_error)
        self.assertEqual(gate.ran, [])

    async def test_instant_commands_and_saved_recipes(self) -> None:
        store = CommandRecipeStore(self.directory / "recipes.sqlite3")
        await store.save("launch my browser", "nova-actions_launch_app", {"name": "chrome"})
        dispatcher = Dispatcher(
            ROOT, True, policy=PolicyEngine(), audit=AuditLog(self.directory / "audit.sqlite3"),
            approvals=make_manager(), enable_gate=True, recipe_store=store, dry_run=True,
        )

        async def no_model(*args, **kwargs) -> str:
            raise AssertionError("a dry run of a saved recipe must not fall through to the model")

        dispatcher._ask_model = no_model  # type: ignore[method-assign]
        with patch("voice_pc_agent.dispatcher.launch_app") as launch:
            opened = await dispatcher.handle("open Chrome")
            replayed = await dispatcher.handle("launch my browser")
        launch.assert_not_called()
        self.assertTrue(opened.spoken.startswith("Dry run: would have "), opened.spoken)
        self.assertFalse(opened.took_real_action)
        self.assertEqual(replayed.category, "dry_run")
        self.assertIsNotNone(await store.lookup("launch my browser"))
        self.assertIsNone(await store.lookup("open Chrome"))  # nothing happened, so nothing to learn

        with patch("voice_pc_agent.dispatcher.get_time", return_value={"spoken": "noon"}):
            self.assertEqual((await dispatcher.handle("what time is it")).spoken, "The time is noon.")


if __name__ == "__main__":
    unittest.main()
