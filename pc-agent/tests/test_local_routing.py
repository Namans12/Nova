from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.dispatcher import Dispatcher, _LOCAL_TOOL_NAMES  # noqa: E402
from voice_pc_agent.policy import Decision, PolicyResult, Tier  # noqa: E402


class _Policy:
    def evaluate(self, action: str) -> PolicyResult:
        return PolicyResult(Decision.ALLOW, Tier.AUTO, "test")


class _Audit:
    async def record(self, **kwargs) -> int:
        return 1

    async def resolve(self, *args) -> None:
        return None

    async def recent(self, limit: int = 20):
        return []


class _Approvals:
    configured = False


class LocalRoutingTests(unittest.IsolatedAsyncioTestCase):
    def make_dispatcher(self) -> Dispatcher:
        return Dispatcher(
            ROOT,
            True,
            policy=_Policy(),
            audit=_Audit(),
            approvals=_Approvals(),
            enable_local_model=True,
        )

    async def test_ordinary_request_uses_local_qwen(self) -> None:
        dispatcher = self.make_dispatcher()
        calls: list[dict] = []

        async def fake_ask(request: str, **kwargs) -> str:
            calls.append({"request": request, **kwargs})
            return "local result"

        dispatcher._ask_pi = fake_ask  # type: ignore[method-assign]
        result = await dispatcher.handle("what's the weather")

        self.assertEqual(result.spoken, "local result")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["provider"], "ollama")
        self.assertEqual(calls[0]["model"], "qwen3:4b-instruct")
        self.assertTrue(calls[0]["local_mode"])

    async def test_common_open_phrase_uses_audited_fast_path(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.enable_gate = True
        with patch("voice_pc_agent.dispatcher.launch_app", return_value={"launched": "chrome"}) as launch:
            result = await dispatcher.handle("open Chrome")

        self.assertEqual(result.spoken, "Opened chrome.")
        self.assertEqual(result.category, "fast_action")
        self.assertTrue(result.took_real_action)
        launch.assert_called_once_with("chrome")

    async def test_explicit_codex_request_stays_on_cloud_provider(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.pi_provider = "openai-codex"
        dispatcher.pi_model = "gpt-5.6-luna"
        calls: list[dict] = []

        async def fake_ask(request: str, **kwargs) -> str:
            calls.append({"request": request, **kwargs})
            return "cloud result"

        dispatcher._ask_pi = fake_ask  # type: ignore[method-assign]
        result = await dispatcher.handle("ask Codex to inspect the repository")

        self.assertEqual(result.spoken, "cloud result")
        self.assertEqual(calls[0]["request"], "inspect the repository")
        self.assertEqual(calls[0]["provider"], "openai-codex")
        self.assertEqual(calls[0]["model"], "gpt-5.6-luna")
        self.assertFalse(calls[0]["local_mode"])

    def test_local_tool_surface_excludes_privileged_tools(self) -> None:
        self.assertIn("nova-actions_launch_app", _LOCAL_TOOL_NAMES)
        self.assertIn("searxng_searxng_web_search", _LOCAL_TOOL_NAMES)
        self.assertNotIn("desktop-commander_write_file", _LOCAL_TOOL_NAMES)
        self.assertNotIn("windows-mcp_PowerShell", _LOCAL_TOOL_NAMES)
        self.assertNotIn("windows-mcp_Process", _LOCAL_TOOL_NAMES)


if __name__ == "__main__":
    unittest.main()
