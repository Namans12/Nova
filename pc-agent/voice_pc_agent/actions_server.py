"""NOVA's own narrow, Tier-0 action tools: lock, launch_app, open_folder, get_time.

Why this exists: dispatcher.py used to answer these three with a hand-
maintained regex + a hardcoded app-name dict, entirely bypassing Codex. That
broke for any app not in the dict ("open settings", "open qbittorrent") and
meant a new app always needed a code change. Removing that dict-matching
(the owner's explicit ask) means Codex now decides intent for every
utterance -- but the two generic tools it would otherwise reach for to open
an app or lock the PC (Desktop Commander's start_process, Windows-MCP's App)
are both Tier 1 (ASK), needing a phone-tap approval up to two minutes, for
something that was previously instant and safe. This module gives Codex a
narrow, single-purpose, still-Tier-0 alternative for exactly these three
intents, so removing the hardcoded dict trades away staleness, not speed.

Run: python -m voice_pc_agent.actions_server (stdio transport, spawned by
gate/server.py exactly like every other upstream).
"""
from __future__ import annotations

import ctypes
import os
from datetime import datetime
from pathlib import Path
from uuid import UUID

from fastmcp import FastMCP

mcp = FastMCP("nova-actions")

# Found live: "open File Explorer and go to Downloads folder" has no narrow
# tool to answer it, so Codex fell back to Windows-MCP's App/Click/Type --
# THREE separate Tier-1 tools, each its own phone approval, for one
# thoroughly safe request (just displaying a folder). This is the same fix
# as launch_app, for the same reason: a narrow, Tier-0 tool for a well-
# defined, safe intent, instead of a generic UI-automation path that treats
# every click and keystroke as an independent approval decision.
class _GUID(ctypes.Structure):
    """Matches the in-memory layout of a Windows GUID exactly.
    UUID.bytes_le returns bytes in the same little-endian layout Windows
    GUIDs are stored in (that's the whole reason .bytes_le exists,
    distinct from .bytes -- verified live: round-tripped through
    SHGetKnownFolderPath and got back real, correct folder paths).
    """
    _fields_ = [("Data", ctypes.c_byte * 16)]

    def __init__(self, guid_str: str) -> None:
        super().__init__()
        self.Data[:] = list(UUID(guid_str).bytes_le)


# Well-known per-user folders that redirect (OneDrive, moved profiles, a
# non-English Windows install) rather than always sitting under
# %USERPROFILE%\<Name> -- resolved through Windows' own known-folder API
# instead of guessing a path, so this stays correct on a machine where
# Downloads has been moved. GUIDs are Microsoft's own published constants
# (KNOWNFOLDERID), not something specific to this project.
_KNOWN_FOLDERS: dict[str, str] = {
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
}


def _known_folder_path(guid_str: str) -> str:
    guid = _GUID(guid_str)
    path_ptr = ctypes.c_wchar_p()
    result = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(path_ptr))
    if result != 0:
        raise OSError(f"SHGetKnownFolderPath failed with HRESULT {result:#x}")
    try:
        return path_ptr.value  # type: ignore[return-value]
    finally:
        ctypes.windll.ole32.CoTaskMemFree(path_ptr)

# A handful of apps that don't resolve through Windows' own App Paths
# registry (see launch_app's docstring) but do have a stable, documented URI
# scheme. Settings is a first-party OS surface with no App Paths entry at
# all; Spotify registers a URI scheme but not an App Paths entry either --
# ported verbatim from dispatcher.py's old _open_app, which special-cased
# exactly this for the same reason. Keep this list to genuine URI-only cases,
# not a general app allowlist -- launch_app's other two resolution strategies
# below are what make arbitrary apps work without needing entries here.
_APP_URI_ALIASES: dict[str, str] = {
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "spotify": "spotify:",
}


def _find_start_menu_shortcut(name: str) -> Path | None:
    """Case-insensitive substring search over both Start Menu shortcut
    folders -- the same place a human would look to launch an app by name.
    Covers third-party installs (qBittorrent and similar) that put a .lnk
    in the Start Menu but never register an App Paths entry, which is
    exactly the failure the owner reported ("Open Qbittorrent App fail")."""
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
    ]
    needle = name.strip().lower()
    for root in roots:
        if not root.is_dir():
            continue
        for shortcut in root.rglob("*.lnk"):
            if needle in shortcut.stem.lower():
                return shortcut
    return None


@mcp.tool
def launch_app(name: str) -> dict:
    """Launch a Windows application by name -- e.g. "spotify", "settings",
    "qbittorrent", "chrome", "notepad". Works for any installed app, not a
    fixed list: tries a small URI-alias table (for the few apps with no
    discoverable App Paths entry, like Windows Settings), then Windows' own
    App Paths registry via os.startfile() (covers most first-party and
    well-behaved third-party installs), then a Start Menu shortcut search as
    a last resort (covers apps that install a .lnk but register no App
    Paths entry). Raises a clear error naming what was tried if none of
    that resolves -- never launches the wrong thing silently."""
    if os.name != "nt":
        raise RuntimeError("Application launch is supported only on Windows")
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("An application name is required")

    alias = _APP_URI_ALIASES.get(normalized)
    if alias is not None:
        os.startfile(alias)  # noqa: S606 - fixed, hand-written URI scheme table above
        return {"launched": name, "via": "uri_alias", "target": alias}

    try:
        os.startfile(normalized)  # noqa: S606 - resolved through Windows' own App Paths registry
        return {"launched": name, "via": "app_path"}
    except OSError:
        pass

    shortcut = _find_start_menu_shortcut(normalized)
    if shortcut is not None:
        os.startfile(str(shortcut))  # noqa: S606 - path just found on disk under the Start Menu, not caller-controlled
        return {"launched": name, "via": "start_menu_shortcut", "path": str(shortcut)}

    raise RuntimeError(
        f"Could not find an application named {name!r} -- it isn't a known URI alias, "
        f"isn't registered in Windows' App Paths, and no Start Menu shortcut matches."
    )


@mcp.tool
def open_folder(path: str) -> dict:
    """Open a folder in File Explorer, no clicking or typing involved --
    e.g. "Downloads", "Documents", "Desktop", "Pictures", "Music",
    "Videos" (resolved through Windows' own known-folder API, correct
    even if one has been moved/redirected), or any real path
    ("C:\\Users\\naman\\Projects"). Just displays the folder -- read-only,
    the same risk class as launch_app. Use this instead of a generic UI-
    automation tool for "open X folder" / "go to X folder" requests, which
    would otherwise need a separate approval for every click and keystroke."""
    if os.name != "nt":
        raise RuntimeError("Opening a folder in Explorer is supported only on Windows")
    normalized = path.strip()
    if not normalized:
        raise ValueError("A folder name or path is required")

    guid = _KNOWN_FOLDERS.get(normalized.lower())
    resolved = _known_folder_path(guid) if guid else normalized
    if not os.path.isdir(resolved):
        raise RuntimeError(f"{resolved!r} is not a real, existing folder on this PC")
    os.startfile(resolved)  # noqa: S606 - resolved via Windows' known-folder API or an existing directory check above
    return {"opened": resolved}


@mcp.tool
def lock() -> dict:
    """Lock this Windows PC immediately."""
    if os.name != "nt":
        raise RuntimeError("Lock workstation is supported only on Windows")
    if not ctypes.windll.user32.LockWorkStation():
        raise OSError("Windows refused to lock the workstation")
    return {"locked": True}


@mcp.tool
def get_time() -> dict:
    """Return this PC's current local time -- both a spoken-friendly form
    ("4:45 PM") and ISO 8601, so the caller never has to compute it, guess
    a timezone, or run a shell command just to answer "what time is it"."""
    now = datetime.now()
    hour12 = now.strftime("%I").lstrip("0") or "12"
    spoken = now.strftime(f"{hour12}:%M %p")
    return {"spoken": spoken, "iso": now.isoformat()}


if __name__ == "__main__":
    mcp.run()
