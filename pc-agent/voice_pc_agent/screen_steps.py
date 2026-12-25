"""Finds controls by name and carries out several screen steps in one go.

This saves time only by asking the model less often. Every step is a tool call
of its own through the gate, so the policy, the click check, approvals, the
audit log and Stop treat it like a call the model made itself."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, replace
from statistics import median

from fastmcp import FastMCP

from .policy import DO_STEPS, WINDOWS_MCP_PREFIX
from .run_control import calling_run, current_run, within_run

MAX_STEPS = 10
_FIND_LIMIT_SEC = 1.0  # how long a control may take to appear. A click has already waited half a second
_LOOK_AGAIN_SEC = 0.2
_STILL_GOOD_SEC = 10.0  # how old a look may be, if nothing was done since
# No new step after this. The last one can still need an approval and a slow
# tool call, and the model's program waits 300 s for the whole answer.
_LAST_START_SEC = 30.0
_READ_LIMIT_SEC = 4.0
_SAME_PLACE = 5  # how far from "at" a control may be, in pixels
MAX_SHOWN = 20_000  # characters of the screen sent along with a request
_MAX_TYPED_SHOWN = 40
_MISSING = "there is nothing"
_INCOMPLETE = "... [truncated: reached the"  # Windows-MCP stopped looking, so others may have the same name
_BEHIND = frozenset({"Taskbar", "Desktop", "Program Manager"})  # there whatever the owner is looking at
_LOOSE_TEXT = frozenset({"word", "text"})  # Windows-MCP lists single words of a document too

_BROWSER = re.compile(r"(?:Chrome|Edge|Firefox|Brave|Opera|Vivaldi|Chromium)$")
_WINDOW = re.compile(r'[├└]── window "(.*)"')
_ITEM = re.compile(r'[│ ]*[├└]── \((-?\d+),(-?\d+)\) ([^"]+?) "(.*?)"  \[action: [a-z]+\](.*)')
_KEYS_AT_END = re.compile(r"[\s(]+(?:(?:ctrl|alt|shift|win)\+)+\S+$", re.I)  # "Save    Ctrl+S"


@dataclass(frozen=True)
class Control:
    x: int
    y: int
    kind: str
    name: str
    window: str
    details: str = ""


def screen_text(text: str) -> str:
    """Windows-MCP answers with a list of one text, which arrives as JSON."""
    if text.startswith('["'):
        try:
            text = "\n".join(part for part in json.loads(text) if isinstance(part, str))
        except ValueError:
            pass
    return text.strip()


def controls(text: str) -> list[Control]:
    """The controls in a snapshot that have a name and a position."""
    found, window = [], ""
    for line in text.partition("UI Tree:")[2].split("\n"):
        if match := _WINDOW.fullmatch(line):
            window = match[1]
        elif match := _ITEM.fullmatch(line):
            if match[1] == match[2] == "0":
                continue  # out of view: Windows-MCP lists some of those at the corner of the screen
            found.append(Control(int(match[1]), int(match[2]), match[3], match[4], window, match[5].strip()))
    return found


def _plain(name: str) -> str:
    name = "".join(c for c in unicodedata.normalize("NFKC", name) if unicodedata.category(c) != "Cf" and c not in "'’‘&")
    # "C#" isn't "C", and "-1" isn't "1".
    return " ".join(re.findall(r"[\w+#%]+|-(?=\d)", _KEYS_AT_END.sub("", name).casefold()))


def find(text: str, name: str, at: list[int] | None = None) -> Control | str:
    """The one control with this name, or why there isn't one. Only the whole
    name counts: "Save" must never find "Don't save"."""
    everything = controls(text)
    wanted = _plain(name)
    same = [c for c in everything if c.name.strip() == name.strip()] or [c for c in everything if wanted and _plain(c.name) == wanted]
    same = [c for c in same if c.window not in _BEHIND] or same
    same = [c for c in same if c.kind not in _LOOSE_TEXT] or same
    same = list({(c.x, c.y): c for c in same}.values())
    if at is not None and len(same) > 1:
        same = [c for c in same if abs(c.x - at[0]) <= _SAME_PLACE and abs(c.y - at[1]) <= _SAME_PLACE] or same
    if len(same) == 1:
        return same[0]
    if not same:
        return f'{_MISSING} called "{name}" on the screen'
    listed = "; ".join(f"{c.kind} at [{c.x}, {c.y}]" for c in same[:8])
    return f'{len(same)} things are called "{name}": {listed}. Add "at": [x, y] to say which'


@dataclass(frozen=True)
class _Step:
    tool: str
    arguments: dict
    said: str  # what to call it: 'click "Save"'
    control: str | None = None
    at: list[int] | None = None

    @property
    def types_only(self) -> bool:
        text = self.arguments.get("text", "")
        return self.tool == "Type" and not self.arguments["press_enter"] and not set(text) & set("\r\n\t")


_FIELDS = {
    "click": {"at", "button", "double"}, "type": {"into", "at", "clear", "enter"}, "press": set(), "scroll": {"times"},
}
_HOW = (
    'Each step is one of {"click": "name"}, {"type": "text", "into": "name"}, {"press": "ctrl+s"} or {"scroll": "down"}'
)


def _read_step(step: object) -> _Step:
    kinds = [kind for kind in _FIELDS if isinstance(step, dict) and kind in step]
    if len(kinds) != 1:
        raise ValueError(f"{_HOW}, not {json.dumps(step, default=str)[:200]}")
    kind, value, at = kinds[0], step[kinds[0]], step.get("at")
    extra = set(step) - _FIELDS[kind] - {kind}
    if extra:
        raise ValueError(f"a {kind} step can't have {', '.join(map(str, extra))}")
    if not isinstance(value, str) or not value:
        raise ValueError(f'"{kind}" needs a text')
    if at is not None and not (isinstance(at, list) and len(at) == 2 and all(type(n) is int for n in at)):
        raise ValueError('"at" needs two whole numbers')
    for flag in ("double", "clear", "enter"):
        if not isinstance(step.get(flag, False), bool):
            raise ValueError(f'"{flag}" needs true or false')
    if kind == "click":
        button = step.get("button", "left")
        if button not in {"left", "right"}:
            raise ValueError('"button" is left or right')
        said = f'{"double-" if step.get("double") else "right-" if button == "right" else ""}click "{value}"'
        return _Step("Click", {"button": button, "clicks": 2 if step.get("double") else 1}, said, value, at)
    if kind == "type":
        if not isinstance(step.get("into"), str) or not step["into"]:
            raise ValueError('a type step needs "into", the name of what to type in')
        shown = value if len(value) <= _MAX_TYPED_SHOWN else value[:_MAX_TYPED_SHOWN] + "..."
        said = f'type "{shown}" into "{step["into"]}"{" and press Enter" if step.get("enter") else ""}'
        arguments = {"text": value, "clear": step.get("clear", False), "press_enter": step.get("enter", False)}
        return _Step("Type", arguments, said, step["into"], at)
    if kind == "press":
        return _Step("Shortcut", {"shortcut": value}, f"press {value}")
    times = step.get("times", 5)
    if value not in {"up", "down", "left", "right"} or type(times) is not int or not 1 <= times <= 50:
        raise ValueError("scroll up, down, left or right, 1 to 50 times")
    return _Step(
        "Scroll", {"type": "vertical" if value in {"up", "down"} else "horizontal", "direction": value, "wheel_times": times},
        f"scroll {value}",
    )


def _where_to_scroll(text: str, sideways: bool) -> Control | str:
    """The pointer can be anywhere, such as over another window, and that is
    what would scroll."""
    there = [c for c in controls(text) if c.window not in _BEHIND]
    places = [c for c in there if ("[h:" if sideways else "[v:") in c.details]
    places = [c for c in places if "[focused]" in c.details] or places
    if len(places) > 1:
        listed = "; ".join(f'{c.kind} "{c.name}" at [{c.x}, {c.y}]' for c in places[:8])
        return f"{len(places)} parts of the screen can scroll: {listed}. Use Scroll with loc to say which"
    if places:
        return places[0]
    # For a web page Windows-MCP lists only what is on it, not what scrolls.
    # Something in the middle is more likely in the page than in a side bar.
    if page := [c for c in there if _BROWSER.search(c.window)]:
        x, y = median(c.x for c in page), median(c.y for c in page)
        return min(page, key=lambda c: abs(c.x - x) + abs(c.y - y))
    return "nothing on the screen shows where to scroll. Use Scroll with loc"


class _Failed(Exception):
    """A tool call that was refused or didn't work, with the reason."""


class Screen:
    """Reads the screen and acts on it, through the gate."""

    def __init__(self, gate: FastMCP) -> None:
        self._gate = gate
        self._line = asyncio.Lock()

    async def _call(self, tool: str, arguments: dict) -> str:
        try:
            result = await self._gate.call_tool(f"{WINDOWS_MCP_PREFIX}{tool}", arguments)
        except Exception as error:
            logging.warning("%s failed: %s", tool, error)
            raise _Failed(f"{tool} failed: {error}") from error
        text = "\n".join(part.text for part in result.content if hasattr(part, "text"))
        if result.is_error and not text.startswith("Dry run:"):
            raise _Failed(text)
        return text

    async def _snapshot(self) -> str:
        run = within_run.get() or current_run.get()
        changes = run.changes if run is not None else 0
        text = screen_text(await self._call("Snapshot", {}))
        if run is not None:
            run.seen = (text, time.monotonic(), changes)
        return text

    async def read(self) -> str:
        """What is on the screen, to send along with a request. Empty if it
        can't be read quickly; the model can still look for itself."""
        try:
            return await asyncio.wait_for(self._snapshot(), _READ_LIMIT_SEC)
        except (_Failed, TimeoutError) as error:
            logging.info("Could not read the screen for this request: %s", str(error) or "too slow")
            return ""

    async def quick(self, command: dict) -> tuple[str | None, str]:
        """Carry out a simple command without a model. Returns what to say, or
        None if it isn't clear what was meant, and the screen if it was read."""
        step, text, arguments = _read_step(command), "", {}
        what = step.said.replace("+", " ")
        if step.tool != "Shortcut":
            text = await self.read()
        if step.control is not None:
            found = find(text, step.control)
            if isinstance(found, str) and found.startswith(_MISSING):
                found = find(text, _CONTROL_WORD.sub("", step.control))  # "the Save button"
            if isinstance(found, str) or found.kind in _LOOSE_TEXT or _INCOMPLETE in text:
                return None, text
            arguments = {"loc": [found.x, found.y]}
            what = f"{step.said.partition(' ')[0]} {' '.join(found.name.split())[:60]}"
        elif step.tool == "Scroll":
            place = _where_to_scroll(text, step.arguments["type"] == "horizontal")
            if isinstance(place, str):
                return None, text
            arguments = {"loc": [place.x, place.y]}
        try:
            answer = await self._call(step.tool, {**step.arguments, **arguments})
        except _Failed as error:
            reason = str(error)
            if "approvals aren't set up" in reason:
                return f"I didn't {what}. That needs approval, but approvals aren't set up yet.", text
            if "denied or timed out" in reason:
                return f"I didn't {what}. Approval was denied or timed out.", text
            if "screen changed" in reason:
                return f"I didn't {what}, because the screen changed. Say it again if you still want it.", text
            return f"I couldn't {what}.", text
        if answer.startswith("Dry run:"):
            return f"Dry run: would {what}.", text
        verb, _, rest = what.partition(" ")
        return f"{verb.capitalize()}ed {rest}.", text

    async def _find(self, step: _Step, before: _Step | None) -> tuple[Control | str, str]:
        """An earlier step may only just have opened the menu it is in."""
        text = self._last_look(form=before is not None and before.types_only and step.tool == "Type")
        found = find(text, step.control, step.at)
        if isinstance(found, Control):
            return found, text
        until = time.monotonic() + _FIND_LIMIT_SEC
        while True:
            text = await self._snapshot()
            found = find(text, step.control, step.at)
            if isinstance(found, Control):
                # What an earlier step opened may be about to cover the taskbar's one.
                clear = before is None or found.window not in _BEHIND
            else:
                clear = not found.startswith(_MISSING)
            if clear or time.monotonic() >= until:
                return found, text
            await asyncio.sleep(_LOOK_AGAIN_SEC)

    def _last_look(self, form: bool = False) -> str:
        """Looking is slow, so the look sent with the request is used again if
        nothing was done since. A look after a click isn't, because the click may
        still have been taking effect. Within a form, the look before typing
        does for the next field."""
        run = within_run.get()
        text, when, changes = run.seen
        fits = changes == run.changes - 1 if form else run.changes == 0
        return text if fits and time.monotonic() - when < _STILL_GOOD_SEC else ""

    async def do(self, steps: list, say: str = "") -> str:
        """Carry out the steps in order until one fails. Returns what happened
        and what is on the screen now, for the model. If all of them worked and
        there is something to `say`, that ends the command instead."""
        if not 1 <= len(steps) <= MAX_STEPS:
            return f"Nothing was done: give 1 to {MAX_STEPS} steps."
        try:
            planned = [_read_step(step) for step in steps]
        except ValueError as error:
            return f"Nothing was done: {error}."
        run = calling_run.get()  # once it has waited, another command may be running
        async with self._line:  # two lists at once would mix their steps
            token = within_run.set(run)
            try:
                return await self._carry_out(planned, " ".join(say.split()))
            finally:
                within_run.reset(token)

    async def _carry_out(self, planned: list[_Step], say: str) -> str:
        started, done, problem, text, before, moved = time.monotonic(), [], "", "", None, False
        for step in planned:
            if done and time.monotonic() - started > _LAST_START_SEC:
                problem = f"Not done: {step.said}, because the earlier steps took long. Do the rest in another call."
                break
            arguments = step.arguments
            try:
                if step.tool == "Scroll" and before is None:
                    text = self._last_look() or await self._snapshot()
                    place = _where_to_scroll(text, step.arguments["type"] == "horizontal")
                    if isinstance(place, str):
                        problem = f"Not done: {step.said}, because {place}."
                        break
                    arguments = {**arguments, "loc": [place.x, place.y]}
                elif step.control is not None:
                    if moved:
                        step = replace(step, at=None)  # "at" was right for the screen before that
                    found, text = await self._find(step, before)
                    if isinstance(found, str):
                        problem = f"Not done: {step.said}, because {found}."
                        break
                    arguments = {**arguments, "loc": [found.x, found.y]}
                answer = await self._call(step.tool, arguments)
            except _Failed as error:
                problem = f"Not done: {step.said}. {error}"
                break
            text, before, moved = "", step, moved or not step.types_only  # it has changed
            done.append(answer if answer.startswith("Dry run:") else f"Done: {step.said}.")
        if say and not problem and within_run.get().calls == 1 and not any(line.startswith("Dry run:") for line in done):
            within_run.get().answer_with(say)
            return "\n".join([*done, "The user has been told. You are finished: do nothing more."])
        left = len(planned) - len(done) - 1
        if problem and left > 0:
            problem += f" The {left} after it {'was' if left == 1 else 'were'} not tried."
        if not text:
            try:
                text = await self._snapshot()
            except _Failed as error:
                text = f"(could not be read: {error})"
        return "\n".join([*done, *([problem] if problem else []), "", "The screen now:", text])


def add_steps_tool(gate: FastMCP) -> None:
    screen = Screen(gate)

    @gate.tool(name=DO_STEPS, description=(
        "Do several steps on the screen in order, then return the new screen. Controls are found by their exact name on "
        "the screen as it is when their turn comes, so a step can use something an earlier step opens. "
        f'{_HOW}. A click can also have "button": "right" or "double": true. Typing can also have "clear": true to '
        'replace what is there, or "enter": true to press Enter afterwards. If several controls share a name, add "at": '
        "[x, y], which works only until a step other than typing. Typing clicks the place first, so it needs no click of its own. It stops at the first step that fails, and a "
        "name that isn't there does nothing. So include steps for what you expect to appear, such as an entry of a menu you open. "
        "If these steps complete the whole request, also give `say`: one short spoken sentence about what they did. If every "
        "step works it is read out and you are finished, which is much faster. If one fails it isn't, and you can go on."
    ))
    async def do_steps(steps: list[dict], say: str = "") -> str:
        return await screen.do(steps, say)


# --- Simple commands, which need no model at all ---

_MODIFIERS = {"control": "ctrl", "ctrl": "ctrl", "alt": "alt", "shift": "shift", "windows": "win", "win": "win"}
_KEYS = {
    "enter": "enter", "return": "enter", "escape": "escape", "esc": "escape", "tab": "tab", "space": "space",
    "spacebar": "space", "space bar": "space", "backspace": "backspace", "up": "up", "down": "down", "left": "left",
    "right": "right", "up arrow": "up", "down arrow": "down", "left arrow": "left", "right arrow": "right",
    "page up": "pageup", "page down": "pagedown", **{f"f{n}": f"f{n}" for n in range(1, 13)},
}
_NAMED_KEYS = {"delete": "delete", "home": "home", "end": "end"}  # also names of buttons
_CONTROL_WORD = re.compile(r"\s+(?:button|link|tab|check\s?box|menu(?: item)?|option|icon|item|box|field)$", re.I)
_AMOUNTS = {"a little": 2, "a bit": 2, "a little bit": 2, "a lot": 15}


def _shortcut(said: str) -> str | None:
    """"control shift s" -> "ctrl+shift+s". None if these aren't all keys."""
    words, is_key = re.subn(r"\s+key$", "", said.casefold())
    words, held = " ".join(re.split(r"[\s+-]+", words)), []
    while (first := words.partition(" "))[0] in _MODIFIERS and first[2]:
        held.append(_MODIFIERS[first[0]])
        words = first[2]
    key = _KEYS.get(words) or (_NAMED_KEYS.get(words) if held or is_key else None)
    if key is None and held and re.fullmatch(r"[a-z0-9]", words):
        key = words
    return "+".join([*held, key]) if key else None


def simple_command(said: str) -> dict | None:
    """The one step in "click Save", "scroll down" or "press escape", or None.
    Whether something is really called that is checked against the screen."""
    said = re.sub(r"(?:[\s,]+please)?[\s.!?]*$", "", said.strip(), flags=re.I)
    if match := re.fullmatch(r"scroll\s+(up|down|left|right)(?:\s+(more|again|a\s+(?:little(?:\s+bit)?|bit|lot)))?", said, re.I):
        amount = " ".join((match[2] or "").casefold().split())
        return {"scroll": match[1].casefold(), "times": _AMOUNTS.get(amount, 5)}
    if match := re.fullmatch(r"press\s+(?:the\s+)?(.+)", said, re.I):
        keys = _shortcut(match[1])
        return {"press": keys} if keys else {"click": match[1]}
    if match := re.fullmatch(r"(?:(left|right|double)[\s-]+)?click\s+(?:on\s+)?(?:the\s+)?(.+)", said, re.I):
        how = (match[1] or "").casefold()
        return {"click": match[2], **({"double": True} if how == "double" else {"button": "right"} if how == "right" else {})}
    return None
