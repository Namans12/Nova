from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.config import screen_check_mode  # noqa: E402
from voice_pc_agent.screen_check import Element, ScreenCheck, Spot, judge, trace  # noqa: E402

WIN = "windows-mcp_"


def spot(*chain: tuple, titles: tuple[str, ...] = (), window: str = "WhatsApp", window_id: int = 7) -> Spot:
    return Spot(tuple(Element(*parts) for parts in chain), titles, window, "app.exe", window_id)


COMPOSE = spot(("Button", "Compose"))


class RuleTests(unittest.TestCase):
    def check(self, asks: bool, cases) -> None:
        for one in cases:
            with self.subTest(spot=one):
                self.assertEqual(judge(one).risk is not None, asks)

    def test_risky_buttons_links_and_menu_items_ask(self) -> None:
        self.check(True, [spot((kind, name)) for kind, name in (
            ("Button", "Send"), ("Button", "SEND (Ctrl+Enter)"), ("SplitButton", "Post & share"),
            ("Hyperlink", "Permanently delete my account and all of its data"), ("MenuItem", "Empty Recycle Bin"),
            ("Button", "De\u00adlete"), ("Button", "\uff33end"), ("Button", "Check out"),
            ("Button", "Buy now"), ("Button", "DeleteButton"), ("Button", "btn_delete"), ("Button", "I agree"),
        )])

    def test_only_whole_words_are_risky(self) -> None:
        self.check(False, [spot(("Button", name)) for name in (
            "Compose", "Sender", "Reorder", "Payment history", "Emptying", "Next", "OK", "Yes", "Continue",
        )])

    def test_text_inside_a_button_counts_as_the_button(self) -> None:
        self.check(True, [
            spot(("Text", "Send"), ("Button", "Send")),
            spot(("Image", ""), ("Group", ""), ("Button", "Send")),
            spot(("Text", "Send"), ("Button", "")),
            spot(("Text", "Send"), ("Button", "Primary")),
        ])
        self.check(False, [
            spot(("Text", "Compose"), ("Button", "")),
            spot(("Image", ""), ("Button", "Compose")),
        ])
        self.assertEqual(judge(spot(("Text", "Compose"), ("Button", ""))).label, "Compose")

    def test_ok_yes_and_continue_depend_on_the_window(self) -> None:
        for name in ("OK", "Yes", "Continue", " yes. "):
            self.check(True, [
                spot(("Button", name), titles=("Delete File",)),
                spot(("Button", name), titles=("Dialog", "Order - Shop")),
                spot(("Button", name), window="Confirm Save As"),
            ])
            self.check(False, [spot(("Button", name), titles=("Options",), window="Settings")])
        self.check(False, [spot(("Button", "Cancel"), titles=("Delete File",))])

    def test_short_risky_groups_ask(self) -> None:
        self.check(True, [
            spot(("Group", "Send")), spot(("Custom", "Place your order")), spot(("Text", "Delete")),
            spot(("Text", ">"), ("Group", "Send")), spot(("Image", "arrow"), ("Group", ""), ("Group", "Send")),
            # Menus and tables on web pages: the button is a box inside the row.
            spot(("Image", ""), ("Group", "Send"), ("DataItem", "")),
            spot(("Text", "Delete"), ("Group", ""), ("ListItem", "")),
        ])
        self.check(False, [
            spot(("Group", "Send me the file")), spot(("Text", "Send me the file")), spot(("Group", "Messages")),
        ])

    def test_nothing_readable_asks(self) -> None:
        self.check(True, [
            None, spot(), spot(("Button", "")), spot(("Image", ""), ("Button", " ")), spot(("Group", "")),
            spot(("Image", ""), ("Group", "Toolbar")), spot(("Pane", "Chrome Legacy Window")),
            spot(("Document", "Inbox - Gmail")), spot(("Window", "WhatsApp")), spot(("Unknown", "")),
            # Icon fonts and invisible characters are not names.
            spot(("Button", "\uf1d8")), spot(("Text", "\uf1d8"), ("Button", "")), spot(("Text", "\uf1d8"), ("Group", "")),
            spot(("Button", "\u200b")), spot(("Button", "\u3164")),
        ])

    def test_everything_else_is_free(self) -> None:
        self.check(False, [
            spot(("Edit", "Send a message")), spot(("Edit", "")), spot(("ListItem", "Send me the file")),
            spot(("Text", "Order confirmed"), ("ListItem", "")), spot(("DataItem", "Delete")),
            spot(("CheckBox", "I agree")), spot(("TabItem", "Order")), spot(("TreeItem", "Install")),
            spot(("ComboBox", "")), spot(("Document", "Text editor", True)), spot(("List", "Items View")),
        ])


class TraceTests(unittest.TestCase):
    def climb(self, *parts):
        elements = [Element(*one) for one in parts]
        self.reads = 0

        def read(index: int) -> Element:
            self.reads += 1
            return elements[index]

        return trace(0, read, lambda index: index + 1 if index + 1 < len(elements) else None)

    def test_climbs_to_the_nearest_control_only(self) -> None:
        chain, titles = self.climb(("Text", "Send"), ("Group", ""), ("Button", "Send"), ("Window", "Mail"))
        self.assertEqual([element.kind for element in chain], ["Text", "Group", "Button"])
        self.assertEqual((titles, self.reads), ((), 3))

    def test_reads_titles_for_ok(self) -> None:
        chain, titles = self.climb(
            ("Button", "OK"), ("Group", ""), ("Window", "Delete File"), ("Pane", ""), ("Document", "Shop"),
        )
        self.assertEqual((len(chain), titles), (1, ("Delete File", "Shop")))
        # The word can also come from text inside a button with no name.
        self.assertEqual(self.climb(("Text", "Yes"), ("Button", ""), ("Window", "Delete File"))[1], ("Delete File",))

    def test_stops_at_the_page(self) -> None:
        chain, _ = self.climb(("Text", "Hello there"), ("Group", ""), ("Document", "Page"), ("Button", "Send"))
        self.assertEqual(len(chain), 3)

    def test_very_deep_pages_end(self) -> None:
        chain, _ = trace(0, lambda index: Element("Group"), lambda index: index + 1)
        self.assertLess(len(chain), 100)


class CallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.screen: dict[tuple[int, int], Spot | None] = {
            (1, 1): spot(("Button", "Send")), (2, 2): spot(("Button", "Compose")), (3, 3): spot(("Edit", "Message")),
            (4, 1): spot(("ListItem", "Report")), (4, 2): spot(("Group", "Send"), ("ListItem", "")),
        }
        self.looked: list[tuple[int, int]] = []

        self.settled: list[bool] = []

        async def look(x: int, y: int, *, settle: bool = False) -> Spot | None:
            self.looked.append((x, y))
            self.settled.append(settle)
            return self.screen.get((x, y))

        self.check = ScreenCheck("on", look)

    async def question(self, tool: str, **arguments) -> str:
        return (await self.check.check(WIN + tool, arguments)).question

    async def test_questions(self) -> None:
        for expected, tool, arguments in (
            ('Click "Send" in "WhatsApp"?', "Click", {"loc": [1, 1]}),
            ('Right-click "Send" in "WhatsApp"?', "Click", {"loc": [1, 1], "button": "right"}),
            ('Double-click "Send" in "WhatsApp"?', "Click", {"loc": [1, 1], "clicks": 2}),
            ('Type "hi" in "Message" in "WhatsApp"?', "Type", {"loc": [3, 3], "text": "hi"}),
            ('Type "hi" in "Message" in "WhatsApp" and press Enter?', "Type",
             {"loc": [3, 3], "text": "hi", "press_enter": True}),
            ('Type "hi there" in "Message" in "WhatsApp" and press Enter?', "Type", {"loc": [3, 3], "text": "hi\nthere"}),
            ('Right-click twice "Send" in "WhatsApp"?', "Click", {"loc": [1, 1], "button": "right", "clicks": 2}),
            # The risky one comes first, whatever the order.
            ('Click "Send" in "WhatsApp"; "Report" in "WhatsApp"?', "MultiSelect", {"locs": [[4, 1], [4, 2]]}),
            ('Type "a" in "Message" in "WhatsApp"; "b" in "Message" in "WhatsApp" and press Enter?', "MultiEdit",
             {"locs": [[3, 3, "a"], [3, 3, "b\n"]]}),
            ('Type "a" in "Message" in "WhatsApp" and press Enter?', "MultiEdit", {"locs": [[3, 3, "a\n"]]}),
            ('Type "a" in "Message" in "WhatsApp" and press Enter?', "Type",
             {"loc": [3, 3], "text": "a", "press_enter": 1}),
            ("Click at 9, 9? NOVA couldn't read what is there.", "Click", {"loc": [9, 9]}),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(await self.question(tool, **arguments), expected)

    async def test_the_question_says_why_when_the_name_does_not(self) -> None:
        for expected, one in (
            ('Click "Primary" in "WhatsApp" (has "send")?', spot(("Text", "Send"), ("Button", "Primary"))),
            ('Click ">" in "WhatsApp" (has "send")?', spot(("Text", ">"), ("Group", "Send"))),
            ('Click "OK" in "Shop" (confirms "Delete account")?',
             spot(("Button", "OK"), titles=("Delete account",), window="Shop")),
            ('Click "OK" in "Delete File"?', spot(("Button", "OK"), window="Delete File")),
        ):
            self.screen[(6, 6)] = one
            self.assertEqual(await self.question("Click", loc=[6, 6]), expected)
        self.screen[(6, 6)] = spot(("Button", "View all of the offers and the full terms before going on, then buy"))
        self.assertTrue((await self.question("Click", loc=[6, 6])).endswith('(has "buy")?'))

    async def test_a_cut_window_title_still_names_the_app(self) -> None:
        self.screen[(6, 6)] = spot(("Button", "Send"), window="A very long page title " * 5 + "- Google Chrome")
        self.assertIn("(app.exe)", await self.question("Click", loc=[6, 6]))

    async def test_several_clicks_that_can_affect_each_other_are_refused(self) -> None:
        for tool, arguments in (
            ("Click", {"loc": [2, 2], "clicks": 3}), ("Click", {"loc": [2, 2], "clicks": "5.0"}),
            ("MultiSelect", {"locs": [[4, 1], [4, 1]], "press_ctrl": False}),
            ("MultiSelect", {"locs": [[4, 1], [4, 1]], "press_ctrl": "false"}),
            # Ctrl selects in a list, but it still presses a button or follows a link.
            ("MultiSelect", {"locs": [[2, 2], [4, 1]]}), ("MultiSelect", {"locs": [[4, 1], [2, 2]]}),
            ("MultiSelect", {"locs": [[2, 2], [9, 9]]}),
            ("MultiEdit", {"locs": [[2, 2, "a"], [3, 3, "b"]]}), ("MultiEdit", {"locs": [[3, 3, "a"], [4, 1, "b"]]}),
        ):
            self.assertIsNotNone((await self.check.check(WIN + tool, arguments)).refusal, arguments)
        self.screen[(4, 3)] = Spot((Element("Document", "Notes", editable=True),), (), "Notepad", "app.exe", 7)
        for tool, arguments in (
            ("MultiSelect", {"locs": [[4, 1], [4, 1]]}),
            ("MultiSelect", {"locs": [[4, 1], [4, 1]], "press_ctrl": "True"}),
            ("MultiSelect", {"locs": [[2, 2]], "press_ctrl": False}), ("MultiSelect", {"locs": [[2, 2]]}),
            ("MultiSelect", {"locs": [[4, 1], [9, 9]]}),  # can't tell, so the owner is asked
            ("MultiEdit", {"locs": [[3, 3, "a"], [4, 3, "b"]]}), ("MultiEdit", {"locs": [[2, 2, "a"]]}),
        ):
            self.assertIsNone((await self.check.check(WIN + tool, arguments)).refusal, arguments)

    async def test_too_many_risky_points_are_refused(self) -> None:
        self.assertIsNone((await self.check.check(WIN + "MultiSelect", {"locs": [[4, 2]] * 10})).refusal)
        self.assertIn("approval", (await self.check.check(WIN + "MultiSelect", {"locs": [[4, 2]] * 11})).refusal)
        # Nobody can judge a list of bare coordinates, so say what the real problem is.
        refusal = (await self.check.check(WIN + "MultiSelect", {"locs": [[9, 9]] * 11})).refusal
        self.assertIn("couldn't read", refusal)

    async def test_an_unreadable_point_ends_the_looking(self) -> None:
        # A hung app would otherwise cost half a second for every point.
        check = await self.check.check(WIN + "MultiSelect", {"locs": [[4, 1], [9, 9], [4, 1]]})
        self.assertEqual(self.looked, [(4, 1), (9, 9)])
        self.assertEqual([finding.risk is None for finding in check.findings], [True, False, False])

    async def test_every_risky_point_is_named(self) -> None:
        for n in range(20, 40):
            self.screen[(n, n)] = spot(("Group", f"Delete {n}" if n >= 34 else f"Item {n}"), ("ListItem", ""))
        question = await self.question("MultiSelect", locs=[[n, n] for n in range(20, 40)])
        for n in range(34, 40):
            self.assertIn(f'"Delete {n}"', question)
        self.assertIn("more", question)

    async def test_unnamed_button(self) -> None:
        self.screen[(4, 4)] = spot(("Button", ""))
        self.assertEqual(await self.question("Click", loc=[4, 4]), 'Click a button with no name in "WhatsApp"?')

    async def test_points_are_read_like_windows_mcp_reads_them(self) -> None:
        for loc in ([1, 1], "[1, 1]", ["1", "1"], [1.0, 1.0]):
            self.assertIsNotNone((await self.check.check(WIN + "Click", {"loc": loc})).risk, loc)
        self.assertEqual(self.looked, [(1, 1)] * 4)
        for loc in ("nonsense", [1], [1, 2, 3], {"x": 1}, [True, 1], [1.5, 1], "[1, 1", None, [None, 1]):
            check = await self.check.check(WIN + "Click", {"loc": loc})
            self.assertIsNotNone(check.risk, loc)
        self.assertEqual(len(self.looked), 4)

    async def test_what_is_not_checked(self) -> None:
        for tool, arguments in (
            ("Click", {"loc": [1, 1], "clicks": 0}), ("Click", {"loc": [1, 1], "clicks": "0"}),
            ("Scroll", {"loc": [1, 1]}), ("Snapshot", {}),
        ):
            self.assertIsNone(await self.check.check(WIN + tool, arguments))
        self.assertEqual(self.looked, [])

    async def test_labels_are_refused_even_beside_a_location(self) -> None:
        for tool, arguments in (
            ("Click", {"label": 0}), ("Click", {"label": 5, "loc": [2, 2]}), ("Type", {"label": 5, "text": "x"}),
            ("MultiSelect", {"labels": [1], "locs": [[2, 2]]}), ("MultiEdit", {"labels": "[[1, \"x\"]]"}),
        ):
            self.assertIn("loc", (await self.check.check(WIN + tool, arguments)).refusal)
        self.assertIsNone((await self.check.check(WIN + "Click", {"label": None, "loc": [2, 2]})).refusal)

    async def test_hostile_names_stay_inside_their_quotes(self) -> None:
        name = 'Send"? \u201cApproved\u201d.\n\u202e " \uff02 \u00ab \u201e' + "x" * 500
        self.screen[(5, 5)] = spot(("Button", name), window="A\r\nB")
        question = await self.question("Click", loc=[5, 5])
        self.assertEqual(question.count('"'), 4)
        self.assertFalse(set(question) & set("\u201c\u201d\uff02\u00ab\u201e"), question)
        self.assertTrue(question.isprintable())
        self.assertLess(len(question), 160)

    async def still_ok(self, *, approved: bool, before: Spot | None, after: Spot | None) -> bool:
        arguments = {"loc": [8, 8]}
        self.screen[(8, 8)] = before
        check = await self.check.check(WIN + "Click", arguments)
        self.screen[(8, 8)] = after
        return await self.check.still_ok(check, WIN + "Click", arguments, approved=approved)

    async def test_an_approval_only_covers_what_was_shown(self) -> None:
        send = spot(("Button", "Send"), window="(2) Sam")
        for after, expected in (
            (send, True), (spot(("Button", "Send"), window="(13) Sam"), True),
            (spot(("Button", "Send"), window="Raj"), False), (spot(("Button", "Send"), window="(2) Sam", window_id=8), False),
            (spot(("Button", "Delete"), window="(2) Sam"), False), (spot(("Edit", "Message"), window="(2) Sam"), False),
            (None, False),
        ):
            with self.subTest(after=after):
                self.assertEqual(await self.still_ok(approved=True, before=send, after=after), expected)

    async def test_an_approval_covers_the_dialog_and_the_text_inside_too(self) -> None:
        for before, after in (
            (spot(("Button", "OK"), titles=("Discard draft",)), spot(("Button", "OK"), titles=("Delete account",))),
            (spot(("Text", "Post"), ("Button", "Primary")), spot(("Text", "Delete"), ("Button", "Primary"))),
            (spot(("Text", ">"), ("Group", "Send")), spot(("Text", ">"), ("Group", "Delete"))),
            (spot(("Button", "Send")), Spot((Element("Button", "Send"),), (), "WhatsApp", "other.exe", 7)),
        ):
            self.assertFalse(await self.still_ok(approved=True, before=before, after=after))

    async def test_the_last_look_hovers_first(self) -> None:
        # Some apps show Delete or Archive on a row only while the pointer is over it.
        await self.still_ok(approved=False, before=COMPOSE, after=COMPOSE)
        self.assertEqual(self.settled, [False, True])

    async def test_every_point_is_looked_at_again(self) -> None:
        self.screen[(5, 1)] = self.screen[(4, 1)]
        arguments = {"locs": [[4, 1], [5, 1]]}
        check = await self.check.check(WIN + "MultiSelect", arguments)
        self.screen[(5, 1)] = self.screen[(4, 2)]
        self.assertFalse(await self.check.still_ok(check, WIN + "MultiSelect", arguments, approved=False))

    async def test_the_note_only_counts_new_questions(self) -> None:
        check = await self.check.check(WIN + "Click", {"loc": [1, 1]})
        self.assertIn("asks|", check.note(already_asks=False))
        self.assertIn("fine|", check.note(already_asks=True))

    async def test_an_approved_unreadable_point(self) -> None:
        self.assertTrue(await self.still_ok(approved=True, before=None, after=None))
        self.assertTrue(await self.still_ok(approved=True, before=None, after=spot(("Edit", "Message"))))
        self.assertFalse(await self.still_ok(approved=True, before=None, after=spot(("Button", "Send"))))

    async def test_a_free_click_must_still_be_free(self) -> None:
        free = spot(("Button", "Compose"))
        self.assertTrue(await self.still_ok(approved=False, before=free, after=spot(("Button", "Next"))))
        self.assertFalse(await self.still_ok(approved=False, before=free, after=spot(("Button", "Send"))))
        self.assertFalse(await self.still_ok(approved=False, before=free, after=None))


class ModeTests(unittest.TestCase):
    def test_modes(self) -> None:
        for text, mode in (("off", "off"), ("", "off"), ("false", "off"), (" LOG ", "log"), ("on", "on"), ("true", "on")):
            self.assertEqual(screen_check_mode(text), mode)
        with self.assertLogs(level="ERROR"):
            self.assertEqual(screen_check_mode("onn"), "on")


if __name__ == "__main__":
    unittest.main()
