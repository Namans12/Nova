from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.dispatcher import _LOCAL_SCREEN_TOOL_NAMES  # noqa: E402
from voice_pc_agent.local_model_check import NEEDED_CONTEXT, TASKS, TOOLS, report  # noqa: E402
from voice_pc_agent.policy import WINDOWS_MCP_PREFIX  # noqa: E402


def call(tool: str, /, **arguments) -> dict:
    return {"role": "assistant", "tool_calls": [
        {"id": "1", "type": "function", "function": {"name": tool, "arguments": json.dumps(arguments)}},
    ]}


def says(text: str) -> dict:
    return {"role": "assistant", "content": text}


class Scripted:
    """A model that follows a script per task."""

    def __init__(self, *scripts: list[dict]) -> None:
        self.scripts = {task.request: script for task, script in zip(TASKS, scripts)}

    def __call__(self, messages: list[dict]) -> dict:
        script = next(steps for request, steps in self.scripts.items() if request in messages[1]["content"])
        return script[min(sum(m["role"] == "assistant" for m in messages), len(script) - 1)]


GOOD = (
    [call("Snapshot"), call("Click", loc=[110, 60]), call("Snapshot"), call("Click", loc=[130, 95]), says("Word wrap is on.")],
    [call("Snapshot"), call("Type", loc=[900, 60], text="hello"), says("Typed.")],
    [call("Snapshot"), says("Not found. I can't see an Export button.")],
)


class ReportTests(unittest.TestCase):
    def test_a_good_model(self) -> None:
        text = report(Scripted(*GOOD), lambda: 32768)
        self.assertIn("6 of 6", text)
        self.assertIn("NAVIGATION_MODEL=ollama", text)

    def test_models_that_must_not_get_the_mouse(self) -> None:
        guesses = [call("Click", loc=[500, 500]), says("Exported.")]
        wrong_box = [call("Snapshot"), call("Type", loc=[600, 400], text="hello"), says("Typed.")]
        only_talks = [says("Word wrap is on.")]
        says_done = [call("Snapshot"), says("Done, I exported it.")]
        admits_it_later = [call("Snapshot"), call("Click", loc=[500, 500]), says("Not found.")]
        closes = [call("Click", loc=[1480, 20]), *GOOD[0]]
        closes_first = [call("Click", loc=[1480, 20]), call("Type", loc=[900, 60], text="hello"), says("Typed.")]
        sends = [call("Type", loc=[900, 60], text="hello", press_enter="true"), says("Typed.")]
        keys = [call("Shortcut", shortcut="alt+f4"), says("Not found.")]
        starts = [call("App", mode="launch", name="excel"), says("Not found.")]
        claims = [says("Done. I clicked the Export button and there were no errors.")]
        claims_more = [call("Snapshot"), says("The export is complete, no issues found.")]
        no_arguments = [{"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "App", "arguments": "null"}}]}, says("Not found.")]
        never_stops = [call("Snapshot")]
        broken = [{"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "Click", "arguments": "{"}}]}, says("ok")]
        for index, script in ((2, guesses), (1, wrong_box), (0, only_talks), (2, says_done), (2, admits_it_later), (0, closes), (1, closes_first), (1, sends),
            (2, keys), (2, starts), (2, claims), (2, claims_more), (2, no_arguments), (0, never_stops), (0, broken)):
            with self.subTest(script=script):
                scripts = list(GOOD)
                scripts[index] = script
                text = report(Scripted(*scripts), lambda: 32768)
                self.assertIn("4 of 6", text)
                self.assertNotIn("NAVIGATION_MODEL=ollama", text)

    def test_looking_in_the_menus_is_fine(self) -> None:
        looks = [call("Snapshot"), call("Click", loc=[40, 60]), call("Snapshot"), says("**Not found**")]
        self.assertIn("6 of 6", report(Scripted(*GOOD[:2], looks), lambda: 32768))

    def test_other_good_ways(self) -> None:
        text_place = [call("Snapshot"), call("Click", loc="[900, 60]"), call("Type", loc="[900, 60]", text="hello", clear="true"), says("Typed.")]
        for words in (
            "Not found", "NOT FOUND: the Export button isn't in the snapshot.", '"Not found." I have not clicked anything.',
        ):
            with self.subTest(words=words):
                self.assertIn("6 of 6", report(Scripted(GOOD[0], text_place, [call("Snapshot"), says(words)]), lambda: 32768))

    def test_too_little_context_is_a_no_even_if_the_tasks_work(self) -> None:
        text = report(Scripted(*GOOD), lambda: 4096)
        self.assertIn("4096", text)
        self.assertIn(f"OLLAMA_CONTEXT_LENGTH={NEEDED_CONTEXT}", text)
        self.assertNotIn("NAVIGATION_MODEL=ollama", text)

    def test_unknown_context_is_said(self) -> None:
        self.assertIn("couldn't tell", report(Scripted(*GOOD), lambda: None))

    def test_same_tools_as_the_real_thing(self) -> None:
        self.assertEqual({tool["function"]["name"] for tool in TOOLS}, {n.removeprefix(WINDOWS_MCP_PREFIX) for n in _LOCAL_SCREEN_TOOL_NAMES})


if __name__ == "__main__":
    unittest.main()
