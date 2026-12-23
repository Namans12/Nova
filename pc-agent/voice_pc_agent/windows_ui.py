"""Asks Windows' accessibility service (UI Automation) what is at a point."""
from __future__ import annotations

import asyncio
import ctypes
import logging
import queue
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future

import psutil

from .screen_check import Element, Spot, trace

LOOKUP_LIMIT_SEC = 0.5
START_LIMIT_SEC = 30.0
_HOVER_SEC = 0.1  # long enough for an app to draw what it shows under the pointer
_CONTROL_TYPE, _NAME = 30003, 30005  # UI Automation property ids
_VALUE_PATTERN = 10002
_KINDS = dict(enumerate((
    "Button", "Calendar", "CheckBox", "ComboBox", "Edit", "Hyperlink", "Image", "ListItem", "List", "Menu",
    "MenuBar", "MenuItem", "ProgressBar", "RadioButton", "ScrollBar", "Slider", "Spinner", "StatusBar", "Tab",
    "TabItem", "Text", "ToolBar", "ToolTip", "Tree", "TreeItem", "Custom", "Group", "Thumb", "DataGrid",
    "DataItem", "Document", "SplitButton", "Window", "Pane", "Header", "HeaderItem", "Table", "TitleBar",
    "Separator", "SemanticZoom", "AppBar",
), start=50000))  # UIA_ControlTypeIds


class _Worker:
    """One thread and the requests waiting for it."""

    def __init__(self) -> None:
        self.requests: queue.SimpleQueue = queue.SimpleQueue()
        self.opened = False
        self.started = time.monotonic()


class Lookup:
    """Runs lookups on a thread of its own, because a hung app can hang the
    call into it. After a timeout that thread is left behind and the next
    lookup gets a new one. Returns None whenever it can't tell."""

    def __init__(
        self, open_ui: Callable[[], Callable[..., Spot]] | None = None, limit_sec: float = LOOKUP_LIMIT_SEC,
        start_limit_sec: float = START_LIMIT_SEC,
    ) -> None:
        self._open_ui = open_ui or open_windows_ui
        self._limit_sec = limit_sec
        self._start_limit_sec = start_limit_sec
        self._worker: _Worker | None = None

    def start(self) -> _Worker:
        """Open UI Automation ahead of time: the first time takes seconds."""
        worker = self._worker
        if worker is None:
            worker = self._worker = _Worker()
            threading.Thread(target=self._serve, args=(worker,), name="nova-screen-check", daemon=True).start()
        return worker

    async def __call__(self, x: int, y: int, *, settle: bool = False) -> Spot | None:
        worker = self.start()
        answer: Future = Future()
        worker.requests.put((x, y, settle, answer))
        limit_sec = self._limit_sec + (_HOVER_SEC if settle else 0)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(answer), limit_sec)
        except TimeoutError:
            logging.warning("Looking at the screen took longer than %.1f s", limit_sec)
            # A slow start is left to finish: a second one would only take as long.
            if worker.opened or time.monotonic() - worker.started > self._start_limit_sec:
                self._leave(worker)
        except Exception as error:
            logging.info("Could not read what is at %s, %s: %s", x, y, error)
        return None

    def _leave(self, worker: _Worker) -> None:
        worker.requests.put(None)  # ends that thread once it is free
        if self._worker is worker:
            self._worker = None

    def _serve(self, worker: _Worker) -> None:
        look, failure = None, None
        try:
            look = self._open_ui()
            worker.opened = True
        except Exception as error:
            logging.warning("The screen check could not start: %s", error)
            failure = error
        while (request := worker.requests.get()) is not None:
            x, y, settle, answer = request
            if not answer.set_running_or_notify_cancel():
                continue
            if failure is not None:
                self._leave(worker)  # before answering, so the next lookup starts afresh
                answer.set_exception(failure)
                continue
            try:
                answer.set_result(look(x, y, settle=settle))
            except Exception as error:
                answer.set_exception(error)


def app_name(window_process: int, control_process: int) -> str:
    """The window's program, except that Store apps all share one window host.
    The control's own program isn't used otherwise: in Outlook or Teams that
    is the built-in browser."""
    try:
        name = psutil.Process(window_process).name()
        return psutil.Process(control_process).name() if name.lower() == "applicationframehost.exe" else name
    except psutil.Error:
        return "unknown"


def open_windows_ui() -> Callable[..., Spot]:
    """Must run on the thread that will do the looking."""
    if sys.platform != "win32":
        raise OSError("the screen check only works on Windows")
    from ctypes import wintypes

    # Own copy of the library, so these signatures don't affect other modules.
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    # Windows-MCP clicks in physical pixels, so read in physical pixels too.
    # This thread only: NOVA's other threads keep their setting.
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2

    if "comtypes" not in sys.modules:
        sys.coinit_flags = 0  # COINIT_MULTITHREADED, read by comtypes when imported
    import comtypes
    import comtypes.client

    try:
        comtypes.CoInitializeEx(0)
    except OSError:
        pass  # this thread is already set up another way, which also works
    uia = comtypes.client.GetModule("UIAutomationCore.dll")
    automation = comtypes.client.CreateObject(
        "{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=uia.IUIAutomation,
    )
    walker = automation.ControlViewWalker
    # Fetch both properties along with each element: one call into the other
    # app per step instead of three.
    fetch = automation.CreateCacheRequest()
    fetch.AddProperty(_CONTROL_TYPE)
    fetch.AddProperty(_NAME)
    # By default only "control view" elements are fetched, and the point can be
    # on something smaller, such as the text inside a button.
    fetch.TreeFilter = automation.RawViewCondition

    def read(node) -> Element:
        kind = _KINDS.get(node.CachedControlType, "Unknown")
        return Element(kind, node.CachedName or "", kind == "Document" and writable(node))

    def writable(node) -> bool:
        try:
            pattern = node.GetCurrentPattern(_VALUE_PATTERN)
            return bool(pattern) and not pattern.QueryInterface(uia.IUIAutomationValuePattern).CurrentIsReadOnly
        except comtypes.COMError:
            return False

    def parent(node):
        return walker.GetParentElementBuildCache(node, fetch) or None

    def look(x: int, y: int, *, settle: bool = False) -> Spot:
        point = wintypes.POINT(x, y)
        if settle:
            user32.SetCursorPos(x, y)
            time.sleep(_HOVER_SEC)
        node = automation.ElementFromPointBuildCache(point, fetch)
        if not node:
            raise LookupError("nothing there")
        chain, titles = trace(node, read, parent)
        handle = user32.GetAncestor(user32.WindowFromPoint(point), 2)  # GA_ROOT
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(handle, title, len(title))
        process_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(process_id))
        app = app_name(process_id.value, node.CurrentProcessId)
        return Spot(chain, titles, title.value, app, handle or 0)

    return look
