from __future__ import annotations

import ctypes
import logging
import os
import threading
from collections.abc import Callable

_MODIFIERS = {"alt": 0x0001, "ctrl": 0x0002, "shift": 0x0004, "win": 0x0008}
_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_KEYS = {
    "backspace": 0x08, "pause": 0x13, "esc": 0x1B, "space": 0x20, "end": 0x23, "home": 0x24, "insert": 0x2D,
    **{f"f{number}": 0x6F + number for number in range(1, 13)},
}


def parse_hotkey(text: str) -> tuple[int, int]:
    """(modifiers, virtual key) for RegisterHotKey. Needs at least one
    modifier: a bare key would stop working everywhere else in Windows."""
    *modifiers, key = [part.strip().lower() for part in text.split("+")]
    code = _KEYS.get(key)
    if code is None and len(key) == 1 and key.isascii() and key.isalnum():
        code = ord(key.upper())
    if code is None or not modifiers or any(name not in _MODIFIERS for name in modifiers):
        raise ValueError(f"{text!r} is not a usable hotkey, for example ctrl+alt+backspace")
    combined = 0
    for name in modifiers:
        combined |= _MODIFIERS[name]
    return combined, code


class StopHotkey:
    """Calls `callback` (on its own thread) when the hotkey is pressed, in any
    window. Uses RegisterHotKey, which needs no admin rights and, unlike a
    keyboard hook, never sees any other key."""

    def __init__(self, text: str, callback: Callable[[], None]) -> None:
        self._text = text
        self._modifiers, self._key = parse_hotkey(text)
        self._callback = callback
        self._thread: threading.Thread | None = None
        self._thread_id = 0

    def start(self) -> None:
        if os.name != "nt":
            logging.info("The stop hotkey only works on Windows")
            return
        self._thread = threading.Thread(target=self._listen, name="nova-stop-hotkey", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)

    def _listen(self) -> None:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        if not user32.RegisterHotKey(None, 1, self._modifiers | _MOD_NOREPEAT, self._key):
            logging.error("Could not register the stop hotkey %s; another program may be using it", self._text)
            return
        logging.info("Stop hotkey is %s", self._text)
        try:
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == _WM_HOTKEY:
                    self._callback()
        finally:
            user32.UnregisterHotKey(None, 1)
