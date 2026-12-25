"""Several screen steps in one call, against a pretend desktop behind the real gate."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client, FastMCP

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_approvals import make_manager  # noqa: E402
from voice_pc_agent import screen_steps  # noqa: E402
from voice_pc_agent.audit import AuditLog  # noqa: E402
from voice_pc_agent.gate import build_gate  # noqa: E402
from voice_pc_agent.policy import DO_STEPS, PolicyEngine  # noqa: E402
from voice_pc_agent.run_control import RunControl  # noqa: E402
from voice_pc_agent.screen_check import Element, ScreenCheck, Spot  # noqa: E402
from voice_pc_agent.dispatcher import Dispatcher  # noqa: E402
from voice_pc_agent.run_control import current_run  # noqa: E402
from voice_pc_agent.screen_steps import Control, Screen, controls, find, screen_text, simple_command  # noqa: E402

# As Windows-MCP 0.8.5 writes it.
NOTEPAD = '''Cursor Position: (5, 5)

    Active Desktop:
    {'name': 'Desktop 1'}

    Focused Window:
    Name                 Depth  Status      Width    Height    Handle
-----------------  -------  --------  -------  --------  --------
Untitled - Notepad        0  Normal        800       600      1234

    UI Tree:
    desktop
├── window "Untitled - Notepad"
│   ├── (40,30) menu item "File"  [action: click]
│   ├── (110,30) menu item "View"  [action: click]  [state:Collapsed]
%s│   ├── (600,30) button "Don't Save"  [action: click]
│   ├── (640,30) menu item "Save as…\tCtrl+Shift+S"  [action: click]
│   ├── tool bar "Find"
│   │   ├── (700,30) button "Next"  [action: click]
│   │   └── (740,30) button "Next"  [action: click]
│   └── (400,300) document "Text editor"  [action: scroll]  [focused]  [value:"say "hi""]
└── window "Taskbar"
    ├── (10,590) button "Start"  [action: click]
    └── (90,590) button "File"  [action: click]'''
MENU = '│   ├── (120,60) menu item "Word wrap"  [action: click]  [toggle:Off]\n'


class Desktop:
    """What the pretend Windows shows and what was done to it."""

    def __init__(self) -> None:
        self.menu, self.done, self.looks = False, [], 0
        self.opens_after = 0  # looks before the menu is drawn
        self.in_step = None
        self.filler = ""
        server = FastMCP("windows")

        @server.tool
        def Snapshot():
            self.looks += 1
            shown = self.menu and self.looks > self.opens_after
            return [(NOTEPAD % (MENU if shown else "")) + self.filler]

        @server.tool
        async def Click(loc: list[int], button: str = "left", clicks: int = 1) -> str:
            self.done.append(("Click", *loc, button, clicks))
            self.menu = loc == [110, 30]
            if self.in_step is not None:
                await self.in_step()
            return "clicked"

        @server.tool
        def Type(text: str, loc: list[int], clear: bool = False, press_enter: bool = False) -> str:
            self.done.append(("Type", text, *loc, clear, press_enter))
            return "typed"

        @server.tool
        def Shortcut(shortcut: str) -> str:
            self.done.append(("Shortcut", shortcut))
            return "pressed"

        @server.tool
        def Scroll(loc: list[int] | None = None, type: str = "vertical", direction: str = "down", wheel_times: int = 1) -> str:
            self.done.append(("Scroll", loc, type, direction, wheel_times))
            return "scrolled"

        self.tools = FastMCP("all")
        self.tools.mount(server, namespace="windows-mcp")


class StepsCase(unittest.IsolatedAsyncioTestCase):
    dry_run = False
    screen = None

    async def asyncSetUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.desktop, self.control, self.approvals = Desktop(), RunControl(), make_manager()
        self.audit = AuditLog(Path(folder) / "audit.sqlite3")
        upstream = await self.enterAsyncContext(Client(self.desktop.tools))
        self.gate = build_gate(
            policy=PolicyEngine(), audit=self.audit, approvals=self.approvals, upstream_client=upstream, control=self.control,
            dry_run=self.dry_run, screen=self.screen,
        )
        self.enterContext(patch.multiple(screen_steps, _FIND_LIMIT_SEC=0.15, _LOOK_AGAIN_SEC=0.01))
        self.run_ = self.control.begin()

    async def do(self, *steps, **more) -> str:
        async with Client(self.gate) as client:
            result = await client.call_tool(DO_STEPS, {"steps": list(steps), **more}, raise_on_error=False)
        return "\n".join(part.text for part in result.content)

    async def outcomes(self) -> list[tuple]:
        rows = reversed(await self.audit.recent(limit=50))
        return [(row.action.removeprefix("windows-mcp_"), row.outcome) for row in rows if "Snapshot" not in row.action]


class ReadingTests(unittest.TestCase):
    def test_a_snapshot_is_read(self) -> None:
        import json
        text = NOTEPAD % MENU
        self.assertEqual(screen_text(json.dumps([text])), text)  # how it arrives
        self.assertEqual(screen_text(text), text)
        self.assertEqual(screen_text('["cut off'), '["cut off')
        found = {(c.name, c.window) for c in controls(text)}
        self.assertIn(("Word wrap", "Untitled - Notepad"), found)
        self.assertIn(("Start", "Taskbar"), found)
        self.assertEqual(controls("No elements found."), [])
        self.assertEqual(find(text, "Text editor").details, '[focused]  [value:"say "hi""]')

    def test_only_the_whole_name_counts(self) -> None:
        text = NOTEPAD % ""
        for name, x in (("View", 110), ("view.", 110), ("dont save", 600), ("Don’t Save", 600), ("save as", 640), ("Save As...", 640)):
            with self.subTest(name):
                self.assertEqual(find(text, name).x, x)
        for name in ("Save", "Vie", "", "...", "Word wrap"):
            with self.subTest(name):
                self.assertIn("nothing called", find(text, name))

    def test_the_window_in_use_comes_before_the_taskbar(self) -> None:
        self.assertEqual(find(NOTEPAD % "", "File").window, "Untitled - Notepad")
        self.assertEqual(find(NOTEPAD % "", "Start").window, "Taskbar")

    def test_two_with_one_name(self) -> None:
        self.assertIn("2 things are called", find(NOTEPAD % "", "Next"))
        self.assertIn("[740, 30]", find(NOTEPAD % "", "Next"))
        self.assertEqual(find(NOTEPAD % "", "Next", [741, 31]).x, 740)
        self.assertIn("2 things are called", find(NOTEPAD % "", "Next", [741, 80]))  # nothing is there any more

    def test_what_is_out_of_view_is_not_found(self) -> None:
        # Windows-MCP lists fields further down a page at the corner of the screen.
        self.assertIn("nothing called", find(NOTEPAD % '│   ├── (0,0) edit "Email"  [action: fill]\n', "Email"))

    def test_signs_in_a_name_count(self) -> None:
        text = NOTEPAD % "".join(f'│   ├── ({x},60) button "{name}"  [action: click]\n' for x, name in ((20, "C#"), (40, "-1"), (60, "5%")))
        for name in ("C", "1", "5"):
            self.assertIn("nothing called", find(text, name))
        self.assertEqual(find(text, "c#").x, 20)

    def test_words_of_a_document_are_not_buttons(self) -> None:
        word = '│   ├── (300,300) word "View"  [action: click]\n'
        self.assertEqual(find(NOTEPAD % word, "View"), Control(110, 30, "menu item", "View", "Untitled - Notepad", "[state:Collapsed]"))


class DoingTests(StepsCase):
    async def test_steps_run_in_order_and_show_the_new_screen(self) -> None:
        self.desktop.menu = False
        answer = await self.do({"click": "View"}, {"click": "Word wrap"}, {"type": "hi", "into": "Text editor"}, {"press": "ctrl+s"}, {"scroll": "down"})
        self.assertEqual(self.desktop.done, [
            ("Click", 110, 30, "left", 1), ("Click", 120, 60, "left", 1), ("Type", "hi", 400, 300, False, False),
            ("Shortcut", "ctrl+s"), ("Scroll", None, "vertical", "down", 5),  # where the pointer is by now
        ])
        self.assertIn('Done: click "Word wrap".', answer)
        self.assertNotIn("Not done", answer)
        self.assertIn('window "Untitled - Notepad"\n', answer.partition("The screen now:")[2])
        self.assertNotIn("Word wrap", answer.partition("The screen now:")[2])  # that menu has closed
        self.assertEqual([action for action, _ in await self.outcomes()], [DO_STEPS, "Click", "Click", "Type", "Shortcut", "Scroll"])
        self.assertEqual([step.plain for step in self.run_.steps], ["clicked", "clicked", "typed", "pressed keys"])

    async def test_it_waits_for_a_menu_to_open(self) -> None:
        self.desktop.opens_after = 4
        self.assertNotIn("Not done", await self.do({"click": "View"}, {"click": "Word wrap"}))

    async def test_it_stops_at_the_first_failure(self) -> None:
        answer = await self.do({"click": "File"}, {"click": "Word wrap"}, {"type": "x", "into": "Text editor"}, {"press": "a"})
        self.assertEqual(len(self.desktop.done), 1)
        self.assertIn('Not done: click "Word wrap", because there is nothing called', answer)
        self.assertIn("The 2 after it were not tried", answer)
        self.assertIn("The screen now:", answer)
        self.assertIn("2 things are called", await self.do({"click": "Next"}))

    async def test_nothing_is_done_unless_every_step_makes_sense(self) -> None:
        good = {"click": "File"}
        for bad in (
            {}, {"clck": "File"}, {"click": "File", "press": "a"}, {"click": 3}, {"click": ""}, {"type": "x"}, {"click": "File", "label": 3},
            {"click": "File", "at": ["1", 2]}, {"click": "File", "double": "yes"}, {"click": "File", "button": "middle"},
            {"type": "x", "into": "File", "enter": "false"}, {"scroll": "sideways"}, {"scroll": "down", "times": 500},
            {"PowerShell": "dir"},
        ):
            with self.subTest(bad):
                self.assertIn("Nothing was done", await self.do(good, bad))
        self.assertIn("Nothing was done", await self.do())
        self.assertIn("Nothing was done", await self.do(*[good] * 11))
        self.assertEqual(self.desktop.done, [])

    async def test_pressing_enter_still_needs_a_tap(self) -> None:
        asked = []

        async def publish(request_id: str, description: str) -> None:
            asked.append((description, list(self.desktop.done)))
            self.approvals.resolve(request_id, len(asked) == 1)
        self.approvals._publish = publish
        steps = {"type": "hi", "into": "Text editor", "enter": True}, {"press": "enter"}, {"click": "File"}
        answer = await self.do(*steps)
        self.assertEqual(self.desktop.done, [("Type", "hi", 400, 300, False, True)])  # the second tap said no
        self.assertEqual(asked[0][1], [])  # asked before typing
        self.assertIn("denied or timed out", answer)
        self.assertIn("The 1 after it was not tried", answer)

    async def test_a_wait_for_a_tap_is_not_cut_short(self) -> None:
        async def publish(request_id: str, description: str) -> None:
            async def later() -> None:
                await asyncio.sleep(0.3)
                self.approvals.resolve(request_id, True)
            self.tapping = asyncio.create_task(later())
        self.approvals._publish = publish
        with patch("voice_pc_agent.gate.middleware.TOOL_CALL_LIMIT_SEC", 0.2):
            self.assertIn("Done: press enter", await self.do({"press": "enter"}))

    async def test_later_steps_never_run_under_another_command(self) -> None:
        async def next_command() -> None:
            self.control.end(self.run_)
            self.control.begin()
        self.desktop.in_step = next_command
        answer = await self.do({"click": "View"}, {"press": "ctrl+s"})
        self.assertEqual(len(self.desktop.done), 1)
        self.assertIn("has ended", answer)

    async def test_stop_ends_the_steps(self) -> None:
        async def stop() -> None:
            self.control.close("stopping")
        self.desktop.in_step = stop
        await self.do({"click": "View"}, {"press": "ctrl+s"})
        self.assertEqual(len(self.desktop.done), 1)

    async def test_no_steps_without_a_command(self) -> None:
        self.control.end(self.run_)
        self.assertIn("has ended", await self.do({"click": "View"}))
        self.assertEqual(self.desktop.done, [])

    async def test_the_answer_is_cut_but_what_nova_reads_is_not(self) -> None:
        self.desktop.menu, self.desktop.filler = True, "x" * 5000
        self.run_.result_limit = 700  # the menu is after this
        answer = await self.do({"click": "Word wrap"})
        self.assertEqual(len(self.desktop.done), 1)
        self.assertIn("NOVA left out the rest", answer)

    async def test_no_new_step_when_the_model_may_stop_waiting(self) -> None:
        with patch.object(screen_steps, "_LAST_START_SEC", 0):
            answer = await self.do({"click": "File"}, {"press": "a"})
        self.assertEqual(len(self.desktop.done), 1)
        self.assertIn("in another call", answer)

    async def test_two_lists_do_not_mix(self) -> None:
        async def slow() -> None:
            await asyncio.sleep(0.05)
        self.desktop.in_step = slow
        await asyncio.gather(self.do({"click": "File"}, {"click": "File"}), self.do({"click": "Start"}, {"click": "Start"}))
        places = [step[1] for step in self.desktop.done]
        self.assertIn(places, ([40, 40, 10, 10], [10, 10, 40, 40]))

    async def test_it_looks_again_only_after_something_was_done(self) -> None:
        token = current_run.set(self.run_)
        await Screen(self.gate).read()  # sent with the request
        current_run.reset(token)
        for steps, looks in (
            ([{"click": "View"}], 2),  # that one, and the new screen
            # The click may still have been taking effect at the last look.
            ([{"click": "Word wrap"}, {"type": "a", "into": "Text editor"}, {"type": "b", "into": "Text editor"}], 5),
            ([{"type": "a\n", "into": "Text editor"}, {"type": "b", "into": "Text editor"}], 8),
        ):
            self.approvals._publish = self.yes
            answer = await self.do(*steps)
            self.assertNotIn("Not done", answer)
            self.assertEqual(self.desktop.looks, looks)

    async def test_a_look_can_be_too_old(self) -> None:
        for age, looks in ((0, 2), (11, 3)):
            self.run_, self.desktop.looks = self.control.begin(), 0
            token = current_run.set(self.run_)
            await Screen(self.gate).read()
            current_run.reset(token)
            text, when, changes = self.run_.seen
            self.run_.seen = text, when - age, changes
            await self.do({"click": "File"})
            self.assertEqual(self.desktop.looks, looks)

    async def test_which_of_several_is_not_guessed_after_a_change(self) -> None:
        first = {"click": "Next", "at": [700, 30]}
        self.assertNotIn("Not done", await self.do(first))
        self.assertNotIn("Not done", await self.do({"type": "a", "into": "Text editor"}, first))
        self.desktop.done.clear()
        answer = await self.do(first, {"click": "Next", "at": [740, 30]}, say="Clicked both.")  # the rows may have moved
        self.assertEqual(len(self.desktop.done), 1)
        self.assertIn("2 things are called", answer)
        self.assertFalse(self.run_.answered.is_set())

    async def test_the_taskbar_is_only_used_if_nothing_opens(self) -> None:
        self.desktop.opens_after = 4
        with patch(f"{__name__}.MENU", '│   ├── (120,60) menu item "Start"  [action: click]\n'):
            await self.do({"click": "View"}, {"click": "Start"})
        self.assertEqual(self.desktop.done[-1][1:3], (120, 60))
        await self.do({"click": "File"}, {"click": "Start"})
        self.assertEqual(self.desktop.done[-1][1:3], (10, 590))

    async def test_where_the_first_step_scrolls(self) -> None:
        self.desktop.menu = True
        one, two = '│   ├── (300,310) list "Files"  [action: click]  [v:20%]\n', '│   ├── (50,310) tree "Folders"  [action: click]  [v:0%]\n'
        for shown, place in ((one, [300, 310]), (one + two, None), (one.replace("[v", "[focused]  [v") + two, [300, 310]), ("", None)):
            with self.subTest(shown), patch(f"{__name__}.MENU", shown):
                self.desktop.done.clear()
                answer = await self.do({"scroll": "down"})
                self.assertEqual([step[1] for step in self.desktop.done], [place] if place else [])
                self.assertEqual("with loc" in answer, place is None)

    async def test_the_answer_can_come_with_the_last_steps(self) -> None:
        await self.do({"click": "View"}, {"click": "nothing"}, say="All done.")
        self.assertFalse(self.run_.answered.is_set())  # a step failed, so it isn't true
        looks = self.desktop.looks + 1
        answer = await self.do({"click": "View"}, say="Opened the\nView menu.")
        self.assertEqual((self.run_.answer, self.run_.answered.is_set()), ("Opened the View menu.", True))
        self.assertIn("You are finished", answer)
        self.assertEqual(self.desktop.looks, looks)
        self.assertEqual({outcome for _, outcome in await self.outcomes()}, {"completed"})

    async def test_the_command_goes_on_while_another_call_does(self) -> None:
        asked = asyncio.Event()

        async def publish(request_id: str, description: str) -> None:
            self.request_id = request_id
            asked.set()
        self.approvals._publish = publish
        async with Client(self.gate) as client:
            enter = asyncio.create_task(client.call_tool("windows-mcp_Shortcut", {"shortcut": "enter"}))
            await asked.wait()
            self.assertIn("The screen now:", await self.do({"click": "File"}, say="All done."))
            self.assertFalse(self.run_.answered.is_set())
            self.approvals.resolve(self.request_id, True)
            await enter
        self.assertEqual(self.run_.calls, 0)

    async def yes(self, request_id: str, description: str) -> None:
        self.approvals.resolve(request_id, True)

    async def test_reading_the_screen(self) -> None:
        self.assertIn("UI Tree:", await Screen(self.gate).read())
        self.control.end(self.run_)
        self.assertEqual(await Screen(self.gate).read(), "")


class SimpleCommandTests(unittest.TestCase):
    def test_what_counts_as_simple(self) -> None:
        for said, step in (
            ("click Save", {"click": "Save"}), ("Click on the Save button.", {"click": "Save button"}),
            ("double-click Report", {"click": "Report", "double": True}), ("right click the desktop please", {"click": "desktop", "button": "right"}),
            ("scroll down", {"scroll": "down", "times": 5}), ("scroll up a little bit!", {"scroll": "up", "times": 2}),
            ("scroll down a lot", {"scroll": "down", "times": 15}),
            ("press escape", {"press": "escape"}), ("press the enter key", {"press": "enter"}), ("press control shift s", {"press": "ctrl+shift+s"}),
            ("press ctrl+z", {"press": "ctrl+z"}), ("press alt F4", {"press": "alt+f4"}), ("press page down", {"press": "pagedown"}),
            ("press the delete key", {"press": "delete"}), ("press delete", {"click": "delete"}), ("press play", {"click": "play"}),
            ("press A", {"click": "A"}), ("press control", {"click": "control"}),
        ):
            with self.subTest(said):
                self.assertEqual(simple_command(said), step)
        for said in ("scroll to the bottom", "scroll down until you see prices", "type hello", "what is Save", "open Chrome", "clickbait", "click", "press", ""):
            with self.subTest(said):
                self.assertIsNone(simple_command(said))


class WithoutAModelTests(StepsCase):
    """The same desktop, spoken to through the dispatcher."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.dispatcher = Dispatcher(
            ROOT, True, policy=PolicyEngine(), audit=self.audit, approvals=self.approvals, enable_gate=True, dry_run=self.dry_run,
        )
        self.dispatcher.screen = Screen(self.gate)
        self.asked: list[dict] = []

        async def ask(request: str, **kwargs) -> str:
            self.asked.append(kwargs)
            return "from the model"
        self.dispatcher._ask_model = ask

    async def say(self, said: str) -> str:
        token = current_run.set(self.run_)
        try:
            return (await self.dispatcher.handle(said)).spoken
        finally:
            current_run.reset(token)

    async def test_simple_commands_need_no_model(self) -> None:
        for said, answer, done in (
            ("please click the view menu", "Clicked View.", ("Click", 110, 30, "left", 1)),
            ("double click file", "Double-clicked File.", ("Click", 40, 30, "left", 2)),
            ("press control S", "Pressed ctrl s.", ("Shortcut", "ctrl+s")),
        ):
            with self.subTest(said):
                self.assertEqual(await self.say(said), answer)
                self.assertEqual(self.desktop.done[-1], done)
        self.assertEqual(self.asked, [])
        self.assertEqual(len(self.run_.steps), 3)

    async def test_scrolling_happens_in_the_window_that_scrolls(self) -> None:
        self.desktop.menu = True
        with patch(f"{__name__}.MENU", '│   ├── (300,310) list "Files"  [action: click]  [v:20%]\n'):
            await self.say("scroll down")
        self.assertEqual(self.desktop.done, [("Scroll", [300, 310], "vertical", "down", 5)])
        self.assertEqual(await self.say("scroll up"), "from the model")  # nothing says it can
        self.assertEqual(len(self.desktop.done), 1)
        with patch(f"{__name__}.NOTEPAD", NOTEPAD.replace("Untitled - Notepad", "News - Google Chrome")):
            self.assertEqual(await self.say("scroll up"), "Scrolled up.")
        self.assertEqual(self.desktop.done[-1], ("Scroll", [600, 30], "vertical", "up", 5))

    async def test_a_list_that_was_cut_off_is_not_enough(self) -> None:
        self.desktop.filler = "\n... [truncated: reached the 500-element capture limit"
        self.assertEqual(await self.say("click File"), "from the model")

    async def test_a_screen_that_cannot_be_read_is_tried_once(self) -> None:
        tries = []

        async def slow() -> str:
            tries.append(1)
            return ""
        self.dispatcher.screen.read = slow
        self.assertEqual(await self.say("click File"), "from the model")
        self.assertEqual(len(tries), 1)

    async def test_anything_unclear_goes_to_the_model_with_the_screen(self) -> None:
        for said in ("click Save", "click Next", "click the second result", "ask Codex to click File"):
            with self.subTest(said):
                self.desktop.looks = 0
                self.assertEqual(await self.say(said), "from the model")
                self.assertIn("Don't Save", self.asked[-1]["screen"])
                self.assertEqual(self.desktop.looks, 1)
        self.assertEqual(self.desktop.done, [])

    async def test_a_word_in_a_document_is_no_button(self) -> None:
        self.desktop.menu = True
        with patch(f"{__name__}.MENU", '│   ├── (300,310) word "Submit"  [action: click]\n'):
            self.assertEqual(await self.say("click Submit"), "from the model")
        self.assertEqual(self.desktop.done, [])

    async def test_a_trigger_is_not_the_owner(self) -> None:
        self.run_.from_owner = False
        self.assertEqual(await self.say("click File"), "from the model")

    async def test_which_requests_get_the_screen(self) -> None:
        for said, sent in (
            ("turn on word wrap and type hello", True), ("what does this error mean", True), ("what's on my screen", True),
            ("minimise everything", True), ("how tall is Everest", False), ("type 2 diabetes symptoms", False), ("play some jazz", False),
        ):
            with self.subTest(said):
                await self.say(said)
                self.assertEqual("screen" in self.asked[-1], sent)
        self.dispatcher.enable_local_model = True

        async def up() -> bool:
            return True
        self.dispatcher._local_model_reachable = up
        self.dispatcher.navigation_model = "ollama"
        await self.say("click the second result")
        self.assertTrue(self.asked[-1]["local_mode"])
        self.assertNotIn("screen", self.asked[-1])  # it has no room for it

    async def test_a_screen_that_cannot_be_read_changes_nothing(self) -> None:
        async def broken(*args, **kwargs):
            raise RuntimeError("no Windows-MCP")
        self.dispatcher.screen._gate = type("Gate", (), {"call_tool": broken})()
        for said in ("click File", "scroll down", "turn on word wrap"):
            self.assertEqual(await self.say(said), "from the model")
            self.assertNotIn("screen", self.asked[-1])

    async def test_pressing_enter_asks_first(self) -> None:
        self.assertEqual(self.dispatcher.approvals, self.approvals)

        async def publish(request_id: str, description: str) -> None:
            self.approvals.resolve(request_id, False)
        self.approvals._publish = publish
        self.assertEqual(await self.say("press enter"), "I didn't press enter. Approval was denied or timed out.")
        self.assertEqual((self.desktop.done, self.asked), ([], []))


class SimpleDryRunTests(WithoutAModelTests):
    dry_run = True

    async def test_simple_commands_need_no_model(self) -> None:
        self.assertEqual(await self.say("click File"), "Dry run: would click File.")
        self.assertEqual(self.desktop.done, [])

    test_scrolling_happens_in_the_window_that_scrolls = test_pressing_enter_asks_first = None


class DryRunTests(StepsCase):
    dry_run = True

    async def test_nothing_is_touched(self) -> None:
        answer = await self.do({"click": "File"}, {"press": "enter"})
        self.assertEqual(self.desktop.done, [])
        self.assertEqual(answer.count("Dry run: would have"), 2)
        await self.do({"click": "File"}, say="Opened the File menu.")
        self.assertFalse(self.run_.answered.is_set())


class CheckedTests(StepsCase):
    async def asyncSetUp(self) -> None:
        async def look(x: int, y: int, *, settle: bool = False) -> Spot:
            name = "Send" if x == 40 else "View"
            return Spot((Element("Button", name),), (), "Mail", "mail.exe", 1)
        self.screen = ScreenCheck("on", look)
        await super().asyncSetUp()

    async def test_each_click_is_checked(self) -> None:
        asked = []

        async def publish(request_id: str, description: str) -> None:
            asked.append(description)
            self.approvals.resolve(request_id, False)
        self.approvals._publish = publish
        answer = await self.do({"click": "View"}, {"click": "File"}, {"click": "View"})
        self.assertEqual(asked, ['Click "Send" in "Mail"?'])  # what is there, not what the step called it
        self.assertEqual(len(self.desktop.done), 1)
        self.assertIn("denied or timed out", answer)


if __name__ == "__main__":
    unittest.main()
