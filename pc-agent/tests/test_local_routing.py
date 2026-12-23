from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.dispatcher import Dispatcher, _LOCAL_TOOL_NAMES  # noqa: E402
from voice_pc_agent.command_recipes import CommandRecipeStore  # noqa: E402
from voice_pc_agent.policy import Decision, PolicyResult, Tier  # noqa: E402


class _Policy:
    def evaluate(self, action: str, *, arguments: dict | None = None) -> PolicyResult:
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

    def waited_total(self) -> float:
        return 0.0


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

        async def reachable() -> bool:
            return True

        dispatcher._ask_model = fake_ask  # type: ignore[method-assign]
        dispatcher._local_model_reachable = reachable  # type: ignore[method-assign]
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

    async def test_youtube_slot_phrase_completes_without_starting_the_llm(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.enable_gate = True

        async def should_not_call_pi(*args, **kwargs) -> str:
            raise AssertionError("a bounded YouTube request must not start Pi")

        dispatcher._ask_model = should_not_call_pi  # type: ignore[method-assign]
        with patch("voice_pc_agent.dispatcher.launch_app", return_value={"launched": "chrome"}) as launch:
            result = await dispatcher.handle("YouTube in chrome")

        launch.assert_called_once_with("chrome", "https://www.youtube.com")
        self.assertEqual(result.category, "fast_action")
        self.assertTrue(result.took_real_action)
        self.assertEqual(result.spoken, "Opened YouTube in Chrome.")

    async def test_known_folder_in_file_explorer_remains_a_complete_fast_path(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.enable_gate = True
        with patch("voice_pc_agent.dispatcher.open_folder", return_value={"opened": "Downloads"}) as folder:
            result = await dispatcher.handle("open Downloads folder in File Explorer")

        folder.assert_called_once_with("downloads")
        self.assertEqual(result.category, "fast_action")

    async def test_folder_slot_phrase_without_open_uses_fast_path(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.enable_gate = True
        with patch("voice_pc_agent.dispatcher.open_folder", return_value={"opened": "Downloads"}) as folder:
            result = await dispatcher.handle("downloads folder in new file explorer")

        folder.assert_called_once_with("downloads")
        self.assertEqual(result.category, "fast_action")
        self.assertTrue(result.took_real_action)

    async def test_bare_github_slot_opens_chrome_destination(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.enable_gate = True
        with patch("voice_pc_agent.dispatcher.launch_app", return_value={"launched": "chrome"}) as launch:
            result = await dispatcher.handle("GitHub")

        launch.assert_called_once_with("chrome", "https://github.com")
        self.assertEqual(result.spoken, "Opened GitHub in Chrome.")
        self.assertEqual(result.category, "fast_action")

    async def test_chrome_search_phrase_uses_fast_google_search(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.enable_gate = True
        with patch("voice_pc_agent.dispatcher.google_search") as search:
            result = await dispatcher.handle("search on Chrome for the latest NVIDIA news")

        search.assert_called_once_with("the latest NVIDIA news")
        self.assertEqual(result.category, "fast_action")
        self.assertEqual(result.spoken, "Searching Google for the latest NVIDIA news.")

    async def test_list_downloads_uses_direct_folder_list(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.enable_gate = True
        with patch(
            "voice_pc_agent.dispatcher.list_folder",
            return_value={"total": 3, "items": ["one.txt", "two.pdf", "photos"], "truncated": False},
        ) as folder:
            result = await dispatcher.handle("list the files in my Downloads folder")

        folder.assert_called_once_with("downloads")
        self.assertEqual(result.category, "fast_action")
        self.assertIn("3 items", result.spoken)

    async def test_file_request_is_escalated_to_full_codex_tools(self) -> None:
        dispatcher = self.make_dispatcher()
        calls: list[dict] = []

        async def fake_ask(request: str, **kwargs) -> str:
            calls.append({"request": request, **kwargs})
            return "file result"

        dispatcher._ask_model = fake_ask  # type: ignore[method-assign]
        result = await dispatcher.handle("copy the report file to my Downloads folder")

        self.assertEqual(result.spoken, "file result")
        self.assertEqual(calls[0]["provider"], "openai-codex")
        self.assertFalse(calls[0]["local_mode"])

    async def test_explicit_codex_request_stays_on_cloud_provider(self) -> None:
        dispatcher = self.make_dispatcher()
        dispatcher.pi_provider = "openai-codex"
        dispatcher.pi_model = "gpt-5.6-luna"
        calls: list[dict] = []

        async def fake_ask(request: str, **kwargs) -> str:
            calls.append({"request": request, **kwargs})
            return "cloud result"

        dispatcher._ask_model = fake_ask  # type: ignore[method-assign]
        result = await dispatcher.handle("ask Codex to inspect the repository")

        self.assertEqual(result.spoken, "cloud result")
        self.assertEqual(calls[0]["request"], "inspect the repository")
        self.assertEqual(calls[0]["provider"], "openai-codex")
        self.assertEqual(calls[0]["model"], "gpt-5.6-luna")
        self.assertFalse(calls[0]["local_mode"])

    async def test_repeat_recipe_skips_pi_and_replays_safe_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            dispatcher = Dispatcher(
                ROOT,
                True,
                policy=_Policy(),
                audit=_Audit(),
                approvals=_Approvals(),
                enable_gate=True,
                recipe_store=CommandRecipeStore(Path(directory) / "recipes.sqlite3"),
            )
            await dispatcher.recipe_store.save(
                "could you launch my browser",
                "nova-actions_launch_app",
                {"name": "chrome"},
            )

            async def should_not_call_pi(*args, **kwargs) -> str:
                raise AssertionError("a stored safe recipe should not start Pi")

            dispatcher._ask_model = should_not_call_pi  # type: ignore[method-assign]
            with patch("voice_pc_agent.dispatcher.launch_app", return_value={"launched": "chrome"}) as launch:
                result = await dispatcher.handle("Could you launch my browser?")

            self.assertEqual(result.category, "cached_action")
            self.assertEqual(result.spoken, "Opened chrome.")
            launch.assert_called_once_with("chrome")

    async def test_successful_llm_action_is_learned_as_a_safe_recipe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = CommandRecipeStore(Path(directory) / "recipes.sqlite3")
            dispatcher = Dispatcher(
                ROOT,
                True,
                policy=_Policy(),
                audit=_Audit(),
                approvals=_Approvals(),
                recipe_store=store,
            )
            row = SimpleNamespace(
                id=4,
                outcome="completed",
                action="nova-actions_launch_app",
                utterance='nova-actions_launch_app({"name":"chrome"})',
            )
            await dispatcher._learn_recipe("please launch my browser", 0, [row])
            recipe = await store.lookup("Please launch my browser!")

            self.assertIsNotNone(recipe)
            self.assertEqual(recipe.action, "nova-actions_launch_app")
            self.assertEqual(recipe.arguments, {"name": "chrome"})

    async def test_recipe_key_does_not_store_spoken_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recipes.sqlite3"
            store = CommandRecipeStore(path)
            await store.save("open my private browser password", "nova-actions_launch_app", {"name": "chrome"})

            connection = sqlite3.connect(path)
            try:
                key = connection.execute("SELECT key FROM command_recipes").fetchone()[0]
            finally:
                connection.close()

            self.assertRegex(key, r"^[0-9a-f]{64}$")
            self.assertNotIn("private", key)
            self.assertIsNotNone(await store.lookup("OPEN   MY private browser password!"))

    async def test_legacy_plaintext_recipe_key_is_migrated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recipes.sqlite3"
            CommandRecipeStore(path)
            connection = sqlite3.connect(path)
            try:
                connection.execute(
                    "INSERT INTO command_recipes(key, action, arguments, created_at, last_used_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("open browser", "nova-actions_launch_app", '{"name":"chrome"}', "now", "now"),
                )
                connection.commit()
            finally:
                connection.close()

            store = CommandRecipeStore(path)
            self.assertIsNotNone(await store.lookup("Open browser"))
            connection = sqlite3.connect(path)
            try:
                key = connection.execute("SELECT key FROM command_recipes").fetchone()[0]
            finally:
                connection.close()
            self.assertRegex(key, r"^[0-9a-f]{64}$")

    def test_local_tool_surface_excludes_privileged_tools(self) -> None:
        self.assertIn("nova-actions_launch_app", _LOCAL_TOOL_NAMES)
        self.assertIn("nova-actions_list_folder", _LOCAL_TOOL_NAMES)
        self.assertIn("searxng_searxng_web_search", _LOCAL_TOOL_NAMES)
        self.assertNotIn("desktop-commander_write_file", _LOCAL_TOOL_NAMES)
        self.assertNotIn("windows-mcp_PowerShell", _LOCAL_TOOL_NAMES)
        self.assertNotIn("windows-mcp_Process", _LOCAL_TOOL_NAMES)


if __name__ == "__main__":
    unittest.main()
