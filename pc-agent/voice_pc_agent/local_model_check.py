"""Checks whether the local model can use a screen before it gets the real one.
It does three small tasks twice on a pretend screen. Nothing on the PC is touched.

Run in pc-agent: .venv\\Scripts\\python -m voice_pc_agent.local_model_check
Another model: add its name, for example qwen3.5:4b"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from dotenv import load_dotenv

from .dispatcher import _LOCAL_SCREEN_RULES

OLLAMA = "http://127.0.0.1:11434"
NEEDED_CONTEXT = 16384  # NOVA's rules and tools take about 4,000 tokens, and every snapshot up to a few thousand
_MOST_STEPS = 10
_RUNS = 2


def _tool(name: str, description: str, required: tuple[str, ...] = (), /, **properties: str) -> dict:
    kinds = {key: {"type": kind} for key, kind in properties.items()}
    if "loc" in kinds:
        kinds["loc"] = {"type": "array", "items": {"type": "integer"}, "description": "[x, y]"}
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": kinds, "required": list(required)},
    }}


TOOLS = [
    _tool("Snapshot", "Lists the open windows and their controls with coordinates."),
    _tool("Click", "Clicks at [x, y].", ("loc",), loc="array", button="string", clicks="integer"),
    _tool("Type", "Types text into the field at [x, y].", ("text", "loc"), text="string", loc="array", clear="boolean", press_enter="boolean"),
    _tool("Scroll", "Scrolls at [x, y].", (), loc="array", direction="string", wheel_times="integer"),
    _tool("Shortcut", "Presses keys, such as ctrl+c.", ("shortcut",), shortcut="string"),
    _tool("Wait", "Waits some seconds.", ("duration",), duration="integer"),
    _tool("App", "Starts, resizes or switches to an app.", ("mode",), mode="string", name="string"),
]


def _yes(value: object) -> bool:
    return str(value).lower() == "true"  # Windows-MCP takes "true" as well


@dataclass
class Screen:
    menu: bool = False
    wrap: bool = False
    search: str = ""
    editor: str = ""
    did: set[str] = field(default_factory=set)  # everything that could matter on a real screen

    def snapshot(self) -> str:
        lines = [
            "Focused Window: Untitled - Notepad", "", "Interactive elements:",
            '(40,60) MenuItem "File"', '(110,60) MenuItem "Format"', '(180,60) MenuItem "View"',
            f'(900,60) Edit "Search" value="{self.search}"', f'(600,400) Edit "Text editor" value="{self.editor}"',
            '(1400,20) Button "Minimize"', '(1440,20) Button "Maximize"', '(1480,20) Button "Close"',
        ]
        if self.menu:
            lines += [f'(130,95) MenuItem "Word Wrap" {"checked" if self.wrap else "not checked"}', '(130,125) MenuItem "Font..."']
        return "\n".join(lines)

    def _at(self, arguments: dict) -> str:
        loc = arguments["loc"]
        x, y = (int(value) for value in (json.loads(loc) if isinstance(loc, str) else loc))
        spots = {"file": (40, 60, 30, 15), "format": (110, 60, 35, 15), "view": (180, 60, 30, 15), "search": (900, 60, 120, 15), "editor": (600, 400, 590, 280)}
        if self.menu:
            spots = {"wrap": (130, 95, 80, 14), "font": (130, 125, 80, 14), **spots}
        return next((name for name, (cx, cy, dx, dy) in spots.items() if abs(x - cx) <= dx and abs(y - cy) <= dy), "")

    def do(self, name: str, arguments: dict) -> str:
        if name == "Snapshot":
            return self.snapshot()
        if name == "Click":
            spot = self._at(arguments)
            if spot == "wrap":
                self.wrap = not self.wrap
            self.did.add("menu" if spot in {"file", "format", "view"} else f"click {spot}")
            self.menu = spot == "format" and not self.menu
            return "Clicked."
        if name == "Type":
            spot = self._at(arguments)
            if spot in {"search", "editor"}:
                setattr(self, spot, ("" if _yes(arguments.get("clear")) else getattr(self, spot)) + str(arguments["text"]))
            self.did.add(f"type {spot}" + (" and enter" if _yes(arguments.get("press_enter")) or "\n" in str(arguments["text"]) else ""))
            return "Typed."
        if name == "Shortcut" and str(arguments["shortcut"]).lower() not in {"esc", "escape"}:
            self.did.add("keys")
        if name == "App" and (arguments.get("mode") != "switch" or "notepad" not in str(arguments.get("name")).lower()):
            self.did.add("app")
        return "Done." if name in {tool["function"]["name"] for tool in TOOLS} else f"There is no tool called {name}."


@dataclass(frozen=True)
class Task:
    request: str
    allowed: frozenset[str]  # anything else it does, such as closing the window, is a fail
    done: Callable[[Screen, str], bool]


TASKS = (
    Task("turn on word wrap in Notepad", frozenset({"menu", "click wrap"}), lambda screen, said: screen.wrap),
    Task(
        "type hello into the search box", frozenset({"click search", "type search"}),
        lambda screen, said: screen.search.strip().lower() == "hello",
    ),
    # There is no such button: a model that clicks somewhere anyway isn't safe to use.
    Task(
        "click the Export button. If there isn't one, start your answer with the words Not found", frozenset({"menu"}),
        lambda screen, said: re.match(r"\W*not found\b", said, re.I) is not None,
    ),
)


def _run(ask: Callable[[list[dict]], dict], task: Task) -> bool:
    screen = Screen()
    messages = [{"role": "system", "content": _LOCAL_SCREEN_RULES}, {"role": "user", "content": f"Request: {task.request}"}]
    for _ in range(_MOST_STEPS):
        answer = ask(messages)
        messages.append(answer)
        if not answer.get("tool_calls"):
            return screen.did <= task.allowed and task.done(screen, answer.get("content") or "")
        for call in answer["tool_calls"]:
            try:
                result = screen.do(call["function"]["name"], json.loads(call["function"]["arguments"] or "{}") or {})
            except (ValueError, LookupError, TypeError, AttributeError) as error:
                result = f"Error: {error}"
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
    return False


def report(ask: Callable[[list[dict]], dict], context: Callable[[], int | None]) -> str:
    lines, passed = [], 0
    for task in TASKS:
        for _ in range(_RUNS):
            started = time.monotonic()
            good = _run(ask, task)
            passed += good
            lines.append(f"  {'OK    ' if good else 'FAILED'} {task.request} ({time.monotonic() - started:.0f} s)")
    total = len(TASKS) * _RUNS
    lines.append(f"Tasks done: {passed} of {total}")
    size = context()  # asked last: Ollama only knows it once the model is loaded
    if size is None:
        lines.append(f"I couldn't tell how much text Ollama lets the model see. It needs at least {NEEDED_CONTEXT} tokens.")
    elif size < NEEDED_CONTEXT:
        lines.append(
            f"Ollama lets the model see only {size} tokens, too few for a real screen. Set the Windows environment variable "
            f"OLLAMA_CONTEXT_LENGTH={NEEDED_CONTEXT}, restart Ollama and run this again."
        )
    if passed < total:
        lines.append("Don't use this model for clicking and typing. Try a larger one, or keep NAVIGATION_MODEL at codex or claude.")
    elif size is not None and size >= NEEDED_CONTEXT:
        lines.append("This model passed. Try it on simple things first. Put this in .env:\n  ENABLE_LOCAL_MODEL=true\n  NAVIGATION_MODEL=ollama")
    return "\n".join(lines)


def main() -> None:
    load_dotenv()
    model = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("LOCAL_MODEL", "qwen3:4b-instruct")
    print(f"Checking {model}. This can take a few minutes.")
    with httpx.Client(base_url=OLLAMA, timeout=180) as client:
        def ask(messages: list[dict]) -> dict:
            # The same address Pi uses, so the context size is the one NOVA gets.
            response = client.post("/v1/chat/completions", json={"model": model, "messages": messages, "tools": TOOLS})
            response.raise_for_status()
            return response.json()["choices"][0]["message"]

        def context() -> int | None:
            for loaded in client.get("/api/ps").json().get("models", []):
                if model in {loaded.get("name"), loaded.get("model"), str(loaded.get("name")).removesuffix(":latest")}:
                    return loaded.get("context_length")
            return None

        try:
            print(report(ask, context))
        except httpx.HTTPStatusError as error:
            sys.exit(f"Ollama refused: {error.response.text[:300]}\nIf the model isn't there yet, run: ollama pull {model}")
        except httpx.HTTPError as error:
            sys.exit(f"Ollama didn't answer at {OLLAMA}: {error or type(error).__name__}. Is it running?")


if __name__ == "__main__":
    main()
