"""The threading around the Windows lookup, with a stand-in for Windows itself.
Reading real controls is on docs/windows-checklist-click-check.md."""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.screen_check import Element, Spot  # noqa: E402
from voice_pc_agent.windows_ui import _KINDS, Lookup, app_name  # noqa: E402

SPOT = Spot((Element("Button", "Send"),), (), "WhatsApp", "app.exe", 7)


class LookupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.opened = 0
        self.settled: list[bool] = []
        self.threads: list[threading.Thread] = []
        self.unstick = threading.Event()
        self.addCleanup(self.unstick.set)

    def open_ui(self):
        self.opened += 1
        self.threads.append(threading.current_thread())

        def look(x: int, y: int, *, settle: bool = False) -> Spot:
            self.settled.append(settle)
            if settle:
                time.sleep(0.1)  # the wait for the app to draw what it shows under the pointer
            if x == 13:
                raise OSError("no element there")
            if x == 99:
                self.unstick.wait(10)
            return SPOT

        return look

    def test_control_types_are_numbered_like_windows_does(self) -> None:
        # Spot checks along the list, so one missing name can't shift the rest.
        for number, kind in (
            (50000, "Button"), (50005, "Hyperlink"), (50011, "MenuItem"), (50020, "Text"), (50026, "Group"),
            (50031, "SplitButton"), (50033, "Pane"), (50040, "AppBar"),
        ):
            self.assertEqual(_KINDS[number], kind)

    async def test_answers_from_one_thread_of_its_own(self) -> None:
        lookup = Lookup(self.open_ui)
        self.assertEqual([await lookup(1, 1), await lookup(2, 2)], [SPOT, SPOT])
        self.assertEqual(self.opened, 1)
        self.assertIsNot(self.threads[0], threading.main_thread())
        self.assertTrue(self.threads[0].daemon)  # must never keep NOVA from exiting

    async def test_a_failed_lookup_is_unreadable_and_the_next_works(self) -> None:
        lookup = Lookup(self.open_ui)
        self.assertIsNone(await lookup(13, 1))
        self.assertEqual(await lookup(1, 1), SPOT)

    async def test_a_hung_lookup_gives_up_and_the_next_works(self) -> None:
        lookup = Lookup(self.open_ui, limit_sec=0.1)
        started = time.monotonic()
        self.assertIsNone(await lookup(99, 1))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(await lookup(1, 1), SPOT)
        self.assertEqual(self.opened, 2)
        self.unstick.set()
        self.threads[0].join(2)
        self.assertFalse(self.threads[0].is_alive())  # the stuck thread ends once it can

    async def test_a_slow_start_is_left_to_finish(self) -> None:
        def slow():
            time.sleep(0.3)
            return self.open_ui()

        lookup = Lookup(slow, limit_sec=0.05)
        self.assertEqual([await lookup(1, 1) for _ in range(3)], [None] * 3)
        await asyncio.sleep(0.4)
        self.assertEqual(await lookup(1, 1), SPOT)
        self.assertEqual(self.opened, 1)

    async def test_a_start_that_never_ends_is_given_up_eventually(self) -> None:
        def stuck_once():
            if not self.opened:
                self.opened += 1
                self.unstick.wait(10)
                raise OSError("too late")
            return self.open_ui()

        lookup = Lookup(stuck_once, limit_sec=0.05, start_limit_sec=0.02)
        self.assertIsNone(await lookup(1, 1))
        self.assertEqual(await lookup(1, 1), SPOT)

    async def test_hovering_is_passed_on_and_not_counted_as_slowness(self) -> None:
        lookup = Lookup(self.open_ui, limit_sec=0.09)
        await lookup(1, 1)
        self.assertEqual(await lookup(1, 1, settle=True), SPOT)
        self.assertEqual(self.settled, [False, True])

    def test_app_names(self) -> None:
        names = {1: "olk.exe", 2: "msedgewebview2.exe", 3: "ApplicationFrameHost.exe", 4: "Calculator.exe"}
        with patch("voice_pc_agent.windows_ui.psutil.Process") as process:
            process.side_effect = lambda pid: type("P", (), {"name": lambda self: names[pid]})()
            self.assertEqual(app_name(1, 2), "olk.exe")  # a web page inside an app belongs to that app
            self.assertEqual(app_name(3, 4), "Calculator.exe")  # Store apps share one window process
        with patch("voice_pc_agent.windows_ui.psutil.Process", side_effect=psutil.NoSuchProcess(1)):
            self.assertEqual(app_name(1, 2), "unknown")

    async def test_a_failed_start_is_tried_again(self) -> None:
        def broken_once():
            if not self.opened:
                self.opened += 1
                raise OSError("UI Automation is not ready")
            return self.open_ui()

        lookup = Lookup(broken_once)
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(await lookup(1, 1))
        self.assertEqual(await lookup(1, 1), SPOT)


if __name__ == "__main__":
    unittest.main()
