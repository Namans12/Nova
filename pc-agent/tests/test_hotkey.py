from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.hotkey import parse_hotkey  # noqa: E402


class HotkeyTests(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(parse_hotkey("ctrl+alt+backspace"), (0x0002 | 0x0001, 0x08))
        self.assertEqual(parse_hotkey(" Ctrl + Shift + F9 "), (0x0002 | 0x0004, 0x78))
        self.assertEqual(parse_hotkey("win+alt+s"), (0x0008 | 0x0001, 0x53))

    def test_rejects_unusable_hotkeys(self) -> None:
        # A bare key would swallow that key everywhere in Windows.
        for text in ("", "s", "ctrl", "ctrl+alt", "ctrl+banana", "ctrl+a+b"):
            with self.assertRaises(ValueError, msg=text):
                parse_hotkey(text)


if __name__ == "__main__":
    unittest.main()
