"""Puts a finished tool call into words, for notes and saved steps."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from .policy import COGMEM_PREFIX, NOVA_ACTIONS_PREFIX, WINDOWS_MCP_PREFIX, is_read_only
from .screen_check import Finding

_KNOWN_FOLDERS = frozenset({"downloads", "documents", "desktop", "pictures", "music", "videos"})
_CLICKS = frozenset({"Click", "Type", "MultiSelect", "MultiEdit"})


@dataclass(frozen=True)
class Step:
    plain: str  # for automatic notes: nothing the model or a web page could have worded
    full: str | None  # for steps the owner asks to keep: names the control. None if it isn't known


def describe(tool: str, arguments: dict | None, findings: tuple[Finding, ...] = ()) -> Step | None:
    """None for calls that change nothing. Typed text, search terms and
    coordinates are never included."""
    arguments = arguments or {}
    if tool.startswith(COGMEM_PREFIX) or is_read_only(tool, arguments):
        return None
    name = str(arguments.get("name") or "an app")
    if tool.startswith(NOVA_ACTIONS_PREFIX):
        action = tool.removeprefix(NOVA_ACTIONS_PREFIX)
        if action == "launch_app":
            site = urlparse(str(arguments.get("url") or "")).hostname
            return Step(f"opened {_safe_name(name)}", f"Open {name}{f' at {site}' if site else ''}")
        if action == "open_folder":
            path = str(arguments.get("path") or "")
            known = path.casefold() in _KNOWN_FOLDERS
            return Step(f"opened the {path.casefold()} folder" if known else "opened a folder", f"Open the folder {path}")
        if action == "google_search":
            return Step("searched Google", "Search Google")
        if action == "youtube_play":
            return Step("played a video on YouTube", "Play a video on YouTube")
    if tool.startswith(WINDOWS_MCP_PREFIX):
        action = tool.removeprefix(WINDOWS_MCP_PREFIX)
        if action in {"Move", "Scroll"} or (action == "Click" and str(arguments.get("clicks", 1)) in {"0", "0.0"}):
            return None
        if action in _CLICKS:
            return _click(action, arguments, findings)
        if action == "Shortcut":
            keys = str(arguments.get("shortcut") or "")
            return Step("pressed keys", f"Press {keys}" if re.fullmatch(r"[\w+ -]{1,30}", keys) else None)
        if action == "App" and arguments.get("mode", "launch") in {"launch", "launch_executable"}:
            return Step(f"opened {_safe_name(name)}", f"Open {name}")
        if action == "App" and arguments.get("mode") == "switch":
            return Step(f"switched to {_safe_name(name)}", f"Switch to {name}")
    short = tool.split("_", 1)[-1]  # the gate's own tool names, never free text
    mode = arguments.get("mode")
    if isinstance(mode, str) and re.fullmatch(r"[a-z_]{1,20}", mode):
        short += f" ({mode})"
    return Step(f"used {short}", f"Use {short}")


def _click(action: str, arguments: dict, findings: tuple[Finding, ...]) -> Step:
    typing = action in {"Type", "MultiEdit"}
    controls = [finding.control for finding in findings]
    if not controls or not all(controls):
        return Step("typed" if typing else "clicked", None)
    where = "; ".join(controls)
    if typing:
        enter = str(arguments.get("press_enter") or False).lower() != "false"
        return Step("typed", f"Type the text in {where}{' and press Enter' if enter else ''}")
    button = arguments.get("button", "left")
    verb = "Right-click" if button == "right" else "Double-click" if str(arguments.get("clicks", 1)) == "2" else "Click"
    return Step("clicked", f"{verb} {where}")


def _safe_name(name: str) -> str:
    return name if re.fullmatch(r"[\w.+-]{1,20}(?: [\w.+-]{1,20}){0,2}", name) else "an app"
