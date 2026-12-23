from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.approvals import ApprovalManager, ApprovalOutcome  # noqa: E402
from voice_pc_agent.config import time_limit_problem  # noqa: E402


def make_manager(timeout_sec: float = 5.0, publish=None) -> ApprovalManager:
    manager = ApprovalManager(
        ntfy_base_url="http://ntfy.invalid", ntfy_topic="topic", approval_token="x" * 16,
        worker_approve_url="http://worker.invalid/approve", timeout_sec=timeout_sec,
    )

    async def no_publish(request_id: str, description: str) -> None:
        return None

    manager._publish = publish or no_publish  # type: ignore[method-assign]
    return manager


class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_tap_during_publish_counts(self) -> None:
        async def publish(request_id: str, description: str) -> None:
            manager.resolve(request_id, True)

        manager = make_manager(publish=publish)
        self.assertEqual(await manager.request("x"), ApprovalOutcome(True, "approved"))

    async def test_deny_all_ends_waits(self) -> None:
        manager = make_manager()
        waits = [asyncio.create_task(manager.request(str(i))) for i in range(2)]
        await asyncio.sleep(0.01)
        self.assertTrue(manager.waiting)
        self.assertEqual(manager.deny_all("stopped"), 2)
        self.assertEqual(await asyncio.gather(*waits), [ApprovalOutcome(False, "stopped")] * 2)
        self.assertFalse(manager.waiting)

    async def test_waited_total_grows_only_while_waiting(self) -> None:
        manager = make_manager()
        self.assertEqual(manager.waited_total(), 0.0)
        # Two waits at once are one stretch of waiting, not two.
        waits = [asyncio.create_task(manager.request(str(i))) for i in range(2)]
        await asyncio.sleep(0.1)
        during = manager.waited_total()
        self.assertGreater(during, 0.05)
        self.assertLess(during, 0.19)
        manager.deny_all("stopped")
        await asyncio.gather(*waits)
        after = manager.waited_total()
        await asyncio.sleep(0.05)
        self.assertEqual(manager.waited_total(), after)

    async def test_failed_notification_is_a_denial_not_a_crash(self) -> None:
        async def publish(request_id: str, description: str) -> None:
            raise OSError("ntfy is down")

        manager = make_manager(publish=publish)
        self.assertEqual(await manager.request("x"), ApprovalOutcome(False, "could_not_send"))
        self.assertFalse(manager.waiting)


class TimeLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        patcher = patch("voice_pc_agent.config.Path.home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def problem(self, config: dict | None, approval_sec: float = 120.0) -> str | None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            if config is not None:
                (workspace / ".pi").mkdir()
                (workspace / ".pi" / "mcp.json").write_text(json.dumps(config), encoding="utf-8")
            return time_limit_problem(workspace, approval_sec)

    def test_time_limits(self) -> None:
        gate = {"nova-gate": {}}
        self.assertIsNotNone(self.problem({"settings": {"requestTimeoutMs": 30000}, "mcpServers": gate}))
        self.assertIsNone(self.problem({"settings": {"requestTimeoutMs": 300000}, "mcpServers": gate}))
        self.assertIsNotNone(self.problem({"settings": {}, "mcpServers": gate}))
        # pi-mcp-extension 1.5.0 accepts a per-server value but never uses it.
        self.assertIsNotNone(self.problem({
            "settings": {"requestTimeoutMs": 30000},
            "mcpServers": {"nova-gate": {"requestTimeoutMs": 300000}},
        }))
        self.assertIsNotNone(self.problem(
            {"settings": {"requestTimeoutMs": 300000}, "mcpServers": gate}, approval_sec=200.0,
        ))
        self.assertIsNone(self.problem(None))

    def test_time_limits_fall_back_to_the_home_config(self) -> None:
        # The extension uses this file when the workspace has none.
        path = self.home / ".pi" / "agent" / "mcp.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {"nova-gate": {}}}), encoding="utf-8")
        self.assertIsNotNone(self.problem(None))
        self.assertIsNone(self.problem({"settings": {"requestTimeoutMs": 300000}}))

    def test_the_committed_config_nests(self) -> None:
        self.assertTrue((ROOT.parent / ".pi" / "mcp.json").is_file())
        self.assertIsNone(time_limit_problem(ROOT.parent, 120.0))


if __name__ == "__main__":
    unittest.main()
