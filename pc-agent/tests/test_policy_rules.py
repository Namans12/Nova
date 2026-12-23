from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.policy import PolicyEngine, narrowed_arguments  # noqa: E402

DC = "desktop-commander_"
WIN = "windows-mcp_"


class PolicyRuleTests(unittest.TestCase):
    def check(self, expected: str, cases) -> None:
        engine = PolicyEngine()
        for action, arguments in cases:
            with self.subTest(action=action, arguments=arguments):
                self.assertEqual(engine.evaluate(action, arguments=arguments).decision.value, expected)

    def test_keys_that_commit_something_ask(self) -> None:
        self.check("ask", [(f"{WIN}Shortcut", {"shortcut": keys}) for keys in (
            "enter", "Return", " ENTER ", "ctrl+enter", "enter+control", "tab+enter", "ctrl+shift+enter",
            "alt+s", "shift+del", "shift+delete", "alt+f4", "win+r", "r+windows", "win+x", "a}{Enter", "", "enter 2", "rctrl+return",
            # Keys go out in the order written, so these all press Enter on its own.
            "enter+shift", "shift+enter+enter", "shift+enter 2",
        )])

    def test_other_keys_do_not_ask(self) -> None:
        self.check("allow", [(f"{WIN}Shortcut", {"shortcut": keys}) for keys in (
            "ctrl+c", "ctrl+v", "shift+enter", " LShift + Return ", "alt+tab", "delete", "win", "ctrl+s", "esc",
        )])

    def test_a_line_break_counts_as_enter(self) -> None:
        self.check("ask", [
            (f"{WIN}Type", {"text": "hi\n", "loc": [1, 2]}),
            (f"{WIN}Type", {"text": "hi\n", "loc": [1, 2], "press_enter": False}),
            (f"{WIN}Type", {"text": "hi\r", "loc": [1, 2]}),
            (f"{WIN}MultiEdit", {"locs": [[1, 2, "hi\r"]]}),
            (f"{WIN}Type", {"text": "hi", "loc": [1, 2], "press_enter": True}),
            (f"{WIN}MultiEdit", {"locs": [[1, 2, "ok"], [3, 4, "hi\n"]]}),
            (f"{WIN}MultiEdit", {"labels": [[1, "hi\n"]]}),
            (f"{WIN}MultiEdit", {"locs": '[[1, 2, "hi\\n"]]'}),
            (f"{WIN}MultiEdit", {"locs": "not json"}),
        ])
        self.check("allow", [
            (f"{WIN}Type", {"text": "hi", "loc": [1, 2]}),
            (f"{WIN}MultiEdit", {"locs": [[1, 2, "hi"]]}),
            (f"{WIN}MultiEdit", {"locs": '[[1, 2, "hi"]]'}),
        ])

    def test_secret_files_are_denied_however_they_are_written(self) -> None:
        self.check("deny", [(f"{DC}read_file", {"path": path}) for path in (
            "C:\\x\\.env", "C:/x/.ENV", "C:\\x\\.env.", "C:\\x\\.env ", "C:\\x\\.env::$DATA", "C:\\x\\y\\..\\.env",
            ".env", ".env.local", "x\\.deploy.env", "x\\.dev.vars", "x\\.dev.vars.prod", ".secrets.json",
            "C:\\Users\\a\\.pi\\agent\\auth.json", "echo-login-data.json", "server.pem", "server.key",
            "C:\\Users\\a\\.ssh\\config", "C:\\Users\\a\\.ssh", "id_rsa", "id_ed25519.bak",
            # Windows short names for .env, auth.json and .ssh
            "C:\\x\\ENV~1", "C:\\x\\AUTH~1.JSO", "C:\\Users\\a\\SSH~1\\config",
            "C:\\Users\\a\\AppData\\Local\\Google\\Chrome\\User Data\\Default\\Login Data",
            "C:\\Users\\a\\AppData\\Local\\Google\\Chrome\\User Data\\Default\\Network\\Cookies",
            "C:\\Users\\a\\AppData\\Roaming\\Mozilla\\Firefox\\Profiles\\p\\logins.json", "file:///C:/x/.env",
        )])

    def test_every_file_tool_is_covered(self) -> None:
        secret = "C:\\x\\.env"
        self.check("deny", [
            (f"{DC}read_multiple_files", {"paths": ["C:\\x\\a.txt", secret]}),
            (f"{DC}read_multiple_files", {"paths": f'["{secret}"]'}),
            (f"{DC}write_file", {"path": secret, "content": "", "mode": "append"}),
            (f"{DC}edit_block", {"file_path": secret}),
            (f"{DC}get_file_info", {"path": secret}),
            (f"{DC}start_search", {"path": secret, "pattern": "x"}),
            (f"{DC}write_pdf", {"path": "C:\\x\\a.pdf", "outputPath": secret}),
            (f"{WIN}FileSystem", {"mode": "read", "path": secret}),
            (f"{WIN}FileSystem", {"mode": "copy", "path": secret, "destination": "C:\\x\\a.txt"}),
            (f"{WIN}FileSystem", {"mode": "copy", "path": "C:\\x\\a.txt", "destination": secret}),
        ])

    def test_searching_hidden_files_is_denied(self) -> None:
        self.check("deny", [
            (f"{DC}start_search", {"path": "C:\\x", "pattern": "x", "includeHidden": value})
            for value in (True, "true", "True", 1)
        ])
        self.check("allow", [
            (f"{DC}start_search", {"path": "C:\\x", "pattern": "x"}),
            (f"{DC}start_search", {"path": "C:\\x", "pattern": "x", "includeHidden": False}),
        ])

    def test_content_searches_leave_secret_files_out(self) -> None:
        # ripgrep lets the last matching pattern win, so ours must come last.
        search = f"{DC}start_search"
        for asked in (None, "", "*", ".env", "*.json"):
            arguments = {"path": "C:\\x", "pattern": "TOKEN", "searchType": "content"}
            if asked is not None:
                arguments["filePattern"] = asked
            before = dict(arguments)
            patterns = narrowed_arguments(search, arguments)["filePattern"].split("|")
            self.assertEqual(arguments, before)
            if asked:
                self.assertEqual(patterns.pop(0), asked)
            self.assertTrue(all(pattern.startswith("!") for pattern in patterns), patterns)
            for expected in ("!.*", "!*.[eE][nN][vV]", "!*.[pP][eE][mM]", "![iI][dD]_[rR][sS][aA]*"):
                self.assertIn(expected, patterns)

    def test_other_calls_are_not_rewritten(self) -> None:
        for action, arguments in (
            (f"{DC}start_search", {"path": "C:\\x", "pattern": "a", "searchType": "files"}),
            # One Office file, already checked by path. Any pattern would hide it.
            (f"{DC}start_search", {"path": "C:\\x\\a.xlsx", "pattern": "a", "searchType": "content"}),
            (f"{DC}read_file", {"path": "C:\\x\\a.txt"}),
            (f"{DC}list_searches", None),
        ):
            self.assertEqual(narrowed_arguments(action, arguments), arguments)

    def test_ordinary_files_still_open(self) -> None:
        self.check("allow", [(f"{DC}read_file", {"path": path}) for path in (
            "C:\\x\\notes.txt", "C:\\x\\.env.example", "C:\\x\\environment.md", "C:\\x\\keyboard.txt",
            "C:\\Users\\LONGNA~1\\notes.txt", "C:\\x\\cookies.md", "C:\\x\\.gitignore",
        )])

    def test_rules_never_loosen_a_tier(self) -> None:
        self.check("ask", [(f"{DC}edit_block", {"file_path": "C:\\x\\a.txt"})])
        self.check("deny", [
            (f"{WIN}FileSystem", {"mode": "delete", "path": "C:\\x\\a.txt"}),
            (f"{WIN}FileSystem", {"path": "C:\\x\\a.txt"}),
            ("made-up_tool", {}),
        ])


if __name__ == "__main__":
    unittest.main()
