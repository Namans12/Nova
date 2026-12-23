"""What is under a click, and whether to ask before clicking it.

Most clicks are harmless, and asking for each one is what flooded the owner's
phone before. A few send, delete, buy or allow something. This looks at the
control under the point and asks only for those, or when it can't tell.

The list of risky words is adapted from Freefall
(https://github.com/walidboulanouar/freefall), used under this licence:

MIT License. Copyright (c) 2026 Freefall contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .policy import WINDOWS_MCP_PREFIX

RISKY_WORDS = frozenset(
    "send submit post publish delete remove erase empty discard uninstall install pay buy purchase order "
    "checkout transfer confirm allow accept agree".split()
)
_CONFIRM_NAMES = frozenset({"ok", "yes", "continue"})

# UI Automation control types, without the "Control" at the end.
_PRESSED = frozenset({"Button", "SplitButton", "Hyperlink", "MenuItem"})
_HARMLESS = frozenset({  # a click selects, focuses or toggles; something else has to commit it
    "Edit", "ListItem", "DataItem", "TreeItem", "CheckBox", "RadioButton", "ComboBox", "TabItem", "Slider",
    "Spinner", "ScrollBar", "Thumb", "HeaderItem", "ProgressBar", "Calendar",
})
_ROWS = frozenset({"ListItem", "DataItem", "TreeItem"})  # web menus and tables put buttons inside these
_SELECTED = _ROWS | {"CheckBox"}  # Ctrl+click adds these to a selection; it still presses a button
_FIELDS = frozenset({"Edit", "ComboBox"})
_PAGE = frozenset({"Window", "Document", "Pane"})  # says nothing about what is under the point
_MAX_CLIMB = 40
_MAX_NAME = 60
_MAX_TYPED = 100
_MAX_NAMED = 5
_MAX_RISKY_AT_ONCE = 10
_LABEL_REFUSED = (
    "Use loc=[x, y] instead of a label. NOVA can't check what a label number points to. "
    "The UI tree from Snapshot lists each control's coordinates."
)
_ONE_AT_A_TIME = "Do these one at a time: a click can change what the next one lands on."
_LOOKS_BLANK = "\u115f\u1160\u2800\u3164\uffa0"  # drawn as empty space, but not classed as spaces
_QUOTES = "\"\u201e\u201a\uff02\u2033\u301d\u301e\u301f\u275d\u275e"
_NOTE = "screen check (log): "


@dataclass(frozen=True)
class Element:
    kind: str
    name: str = ""
    editable: bool = False


@dataclass(frozen=True)
class Spot:
    """What Windows says is at one point."""

    chain: tuple[Element, ...]  # the clicked element first, then what contains it
    titles: tuple[str, ...]  # windows and pages around it, read only for OK, Yes and Continue
    window: str
    app: str
    window_id: int


@dataclass(frozen=True)
class Finding:
    label: str
    place: str  # how to say it: '"Send" in "WhatsApp"'
    app: str
    risk: str | None  # why to ask, or None
    key: tuple | None  # equal keys mean the same control; None means it could not be read
    control: str = ""  # `place` without the reason, or empty if the control has no name


def _clean(text: object, limit: int = _MAX_NAME) -> str:
    """Names come from web pages and other apps, and end up in a question the
    owner answers. Nothing in them may break out of its quotes."""
    visible = "".join(
        "'" if c in _QUOTES or unicodedata.category(c) in {"Pi", "Pf"}  # opening and closing quotes
        else c if c.isprintable() and c not in _LOOKS_BLANK else " "
        for c in str(text)
    )
    visible = " ".join(visible.split())
    return visible if len(visible) <= limit else visible[:limit].rstrip() + "..."


def _blank(name: str) -> bool:
    """True also for icon-font symbols and invisible characters: a Send icon
    can have a "name" that nobody could read."""
    return not _clean(name)


def _words(name: str) -> list[str]:
    name = "".join(c for c in unicodedata.normalize("NFKC", name) if unicodedata.category(c) != "Cf")
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)  # "DeleteButton"
    return re.findall(r"[^\W\d_]+", spaced.casefold())


def _risky_word(name: str) -> str | None:
    words = _words(name)
    if words == ["check", "out"]:
        return "checkout"
    return next((word for word in words if word in RISKY_WORDS), None)


def _is_confirm(name: str) -> bool:
    return " ".join(_words(name)) in _CONFIRM_NAMES


def trace(first: Any, read: Callable[[Any], Element], parent: Callable[[Any], Any]) -> tuple[
    tuple[Element, ...], tuple[str, ...]
]:
    """Climb from the clicked element to the nearest control, page or window.
    A click usually lands on the text or icon inside a button."""
    chain: list[Element] = []
    node = first
    while node is not None and len(chain) < _MAX_CLIMB:
        chain.append(read(node))
        node = parent(node)
        if chain[-1].kind in _PRESSED | _HARMLESS | _PAGE:
            break
    titles: list[str] = []
    if chain and chain[-1].kind in _PRESSED and any(_is_confirm(element.name) for element in chain):
        for _ in range(_MAX_CLIMB):
            if node is None:
                break
            element = read(node)
            if element.kind in _PAGE and not _blank(element.name):
                titles.append(element.name)
            node = parent(node)
    return tuple(chain), tuple(titles)


def judge(spot: Spot | None) -> Finding:
    if spot is None:
        return Finding("", "", "unknown", "couldn't read the screen", None)
    named = [element.name for element in spot.chain if not _blank(element.name)]
    first = spot.chain[0] if spot.chain else Element("Unknown")
    last = spot.chain[-1] if spot.chain else first
    risk: str | None = None
    title = ""

    if last.kind in _PRESSED:
        # The control's own name, or else the text inside it. Both are checked.
        label = last.name if not _blank(last.name) else (named[0] if named else "")
        word = next(filter(None, map(_risky_word, named)), None)
        title = next(filter(_risky_word, (*spot.titles, spot.window)), "")
        if word:
            risk = f"has {word!r}"
        elif not label:
            risk = "has no name"
        elif title and any(map(_is_confirm, named)):
            risk = f"confirms {_clean(title)!r}"
    elif last.kind in _HARMLESS or first.editable:
        label = last.name if last.kind in _HARMLESS else first.name
        if last.kind in _ROWS:
            # A bare word like "Delete" is a menu entry. Longer text is more
            # likely the row's own title, such as an email subject.
            inside = [element.name for element in spot.chain[:-1]
                      if len(element.name.split()) <= (3 if element.kind in {"Group", "Custom"} else 1)]
            word = next(filter(None, map(_risky_word, inside)), None)
            if word:
                risk, label = f"has {word!r}", (named[0] if named else "")
    else:
        label = "" if first.kind in _PAGE else first.name
        # Web apps often draw a button as plain text or a bare box.
        nearest = [element.name for element in spot.chain if element.kind not in _PAGE and not _blank(element.name)]
        short = [name for name in nearest[:2] if len(name.split()) <= 3]
        word = next(filter(None, map(_risky_word, short)), None)
        if word:
            risk = f"has {word!r}"
        elif _blank(label):
            risk = "couldn't tell what is there"

    app = _clean(spot.app)
    window = _clean(spot.window) or app or "an unknown window"
    place = f'"{window}"' + (f" ({app})" if window.endswith("...") else "")
    # Say why it asks, unless the owner can already see it in the name.
    if risk and risk.startswith("has '") and _risky_word(_clean(label)) is None:
        place += f" ({risk.replace(chr(39), chr(34))})"
    elif risk and risk.startswith("confirms ") and _clean(title) != window:
        place += f' (confirms "{_clean(title)}")'
    if not _blank(label):
        what = f'"{_clean(label)}"'
    elif last.kind in _PRESSED:
        what = "a button with no name"
    elif last.kind in _HARMLESS:
        what = "something with no name"
    else:
        what = "somewhere"
    # Numbers and symbols in a title change by themselves: "(3) WhatsApp", "*notes".
    around = tuple(tuple(_words(text)) for text in (spot.window, *spot.titles, *named))
    return Finding(
        _clean(label), f"{what} in {place}", app, risk, (last.kind, label, spot.window_id, around, app, risk),
        "" if _blank(label) else f'{what} in "{window}"',
    )


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = int(value)
    except (ValueError, OverflowError):
        return None
    if isinstance(value, float) and number != value:
        return None
    return number if abs(number) <= 100_000 else None


def _as_list(value: object) -> list | None:
    if isinstance(value, str):  # Windows-MCP accepts a list written as JSON text
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, list) else None


def _as_point(value: object) -> tuple[int, int] | None:
    pair = _as_list(value)
    if pair is None or len(pair) != 2:
        return None
    x, y = map(_as_int, pair)
    return None if x is None or y is None else (x, y)


def _points(tool: str, arguments: dict) -> list[tuple[tuple[int, int] | None, str]]:
    """Every (point, text to type) in a call. None is a point NOVA can't read."""
    if tool in {"Click", "Type"}:
        return [(_as_point(arguments.get("loc")), str(arguments.get("text", "")))]
    items = _as_list(arguments.get("locs"))
    if items is None:
        return [(None, "")]
    if tool == "MultiSelect":
        return [(_as_point(item), "") for item in items]
    return [
        (_as_point(item[:2]), str(item[2])) if isinstance(item, list) and len(item) == 3 else (None, "")
        for item in items
    ]


def _question(tool: str, arguments: dict, points: list, findings: tuple[Finding, ...]) -> str:
    typing = tool in {"Type", "MultiEdit"}
    parts = []
    for (_, text), finding in zip(points, findings):
        if not typing:
            parts.append(finding.place)
        else:
            joiner = "" if finding.place.startswith(("at ", "somewhere")) else "in "
            parts.append(f'"{_clean(text, _MAX_TYPED)}" {joiner}{finding.place}')
    # Risky ones first, and never cut from the list.
    order = sorted(range(len(parts)), key=lambda index: findings[index].risk is None)
    shown = max(_MAX_NAMED, sum(finding.risk is not None for finding in findings))
    listed = "; ".join(parts[index] for index in order[:shown])
    if len(parts) > shown:
        listed += f"; and {len(parts) - shown} more"

    verb = "Type" if typing else "Click"
    if tool == "Click":
        twice = _as_int(arguments.get("clicks", 1)) == 2
        if arguments.get("button", "left") != "left":
            verb = f"{_clean(arguments['button']).capitalize()}-click{' twice' if twice else ''}"
        elif twice:
            verb = "Double-click"
    # The same reading as policy.py, which asks for anything but a plain "no".
    presses_enter = typing and (
        str(arguments.get("press_enter") or False).lower() != "false"
        or any(c in text for _, text in points for c in "\r\n")
    )
    unread = any(finding.key is None for finding in findings)
    return (
        f"{verb} {listed}{' and press Enter' if presses_enter else ''}?"
        + (" NOVA couldn't read what is there." if unread else "")
    )


@dataclass(frozen=True)
class Check:
    findings: tuple[Finding, ...] = ()
    question: str = ""
    refusal: str | None = None

    @property
    def risk(self) -> str | None:
        return next((finding.risk for finding in self.findings if finding.risk), None)

    def note(self, *, already_asks: bool) -> str:
        """One line for the audit log, which report() reads back."""
        if self.refusal:
            return f"{_NOTE}label||{self.refusal}"
        first = next((finding for finding in self.findings if finding.risk), None)
        if first is None or already_asks:
            shown = first or (self.findings[0] if self.findings else None)
            return f"{_NOTE}fine|{shown.app if shown else ''}|{shown.place if shown else ''}"
        what = f'"{first.label}"' if first.label else "no name"
        return f"{_NOTE}asks|{first.app}|{what} ({first.risk})"


class Look(Protocol):
    """What is at a point, or None if it can't tell. `settle` moves the
    pointer there first, because some apps show buttons only under it."""

    async def __call__(self, x: int, y: int, *, settle: bool = False) -> Spot | None: ...


class ScreenCheck:
    def __init__(self, mode: str, look: Look) -> None:
        self.mode = mode
        self._look = look

    async def check(self, action: str, arguments: dict | None, *, settle: bool = False) -> Check | None:
        """None means there is nothing to check in this call."""
        tool = action.removeprefix(WINDOWS_MCP_PREFIX)
        arguments = arguments or {}
        if self.mode == "off" or tool not in {"Click", "Type", "MultiSelect", "MultiEdit"} or tool == action:
            return None
        clicks = _as_int(arguments.get("clicks", 1)) if tool == "Click" else 1
        if clicks == 0:
            return None  # only moves the pointer
        if arguments.get("label") is not None or arguments.get("labels") is not None:
            return Check(refusal=_LABEL_REFUSED)  # Windows-MCP follows the label even if loc is given too

        points = _points(tool, arguments)
        # Holding Ctrl selects things. Without it these are separate clicks,
        # all checked before the first one happens.
        separate = tool == "MultiSelect" and str(arguments.get("press_ctrl", True)).lower() != "true"
        if clicks not in {1, 2} or (separate and len(points) > 1):
            return Check(refusal=_ONE_AT_A_TIME)

        findings = []
        unreadable = False
        for point, _ in points:
            # One failure is enough to ask, and each more could cost half a second.
            spot = await self._look(*point, settle=settle) if point is not None and not unreadable else None
            unreadable = unreadable or spot is None
            finding = judge(spot)
            if finding.key is None:
                place = f"at {point[0]}, {point[1]}" if point is not None else "at an unreadable position"
                finding = Finding("", place, finding.app, finding.risk, None)
            findings.append(finding)
        # All of them were checked before the first one happens, so none may open
        # something over the next. A point that couldn't be read asks instead.
        if len(points) > 1 and not all(self._stays_put(tool, finding) for finding in findings if finding.key):
            return Check(refusal=_ONE_AT_A_TIME)
        if sum(finding.risk is not None for finding in findings) > _MAX_RISKY_AT_ONCE:
            if unreadable:
                return Check(refusal="NOVA couldn't read what is at some of these points. Do a few at a time.")
            return Check(refusal="Too many of these need the owner's approval at once. Do a few at a time.")
        return Check(tuple(findings), _question(tool, arguments, points, tuple(findings)))

    @staticmethod
    def _stays_put(tool: str, finding: Finding) -> bool:
        kind = finding.key[0]
        if tool == "MultiSelect":
            return kind in _SELECTED
        return kind in _FIELDS or (kind == "Document" and finding.risk is None)  # a page only passes if writable

    async def still_ok(self, before: Check, action: str, arguments: dict | None, *, approved: bool) -> bool:
        """Look again just before acting. An approval covers only the control
        it named, and a click that was free must still land on something free."""
        now = await self.check(action, arguments, settle=True)
        if now is None or now.refusal or len(now.findings) != len(before.findings):
            return False
        return all(
            new.risk is None if not approved
            else new.key == old.key or (old.key is None and new.risk is None)
            for old, new in zip(before.findings, now.findings)
        )


def report(rows: list) -> str:
    """How often SCREEN_CHECK=on would have asked, from a log-mode audit log."""
    apps: dict[str, Counter] = defaultdict(Counter)
    checked: Counter = Counter()
    labels = 0
    for row in rows:
        _, found, note = (row.reason or "").partition(_NOTE)
        if not found:
            continue
        verdict, app, detail = note.split("|", 2)
        if verdict == "label":
            labels += 1
            continue
        checked[app] += 1
        if verdict == "asks":
            apps[app][detail] += 1
    if not checked and not labels:
        return "No clicks have been checked yet. Set SCREEN_CHECK=log and use NOVA for a few days."
    lines = []
    for app, count in checked.most_common():
        lines.append(f"{app or 'unknown'}: {count} checked, {apps[app].total()} would have asked")
        lines += [f"    {times} x {detail}" for detail, times in apps[app].most_common(5)]
    if labels:
        lines.append(f"{labels} used a label or too many clicks at once, which SCREEN_CHECK=on refuses")
    return "\n".join(lines)


def main() -> None:
    from .audit import AuditLog

    path = Path(sys.argv[1] if len(sys.argv) > 1 else "audit-log.sqlite3")
    if not path.is_file():
        raise SystemExit(f"No audit log at {path}. Run this from pc-agent, or give the path to the log.")
    print(report(asyncio.run(AuditLog(path).recent(1_000_000))))


if __name__ == "__main__":
    main()
