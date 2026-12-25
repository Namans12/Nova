"""KEEP_MODEL_READY: the model's program is started before there is a request. Uses real processes."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tests.test_relay  # noqa: E402, F401  (stands in for the audio packages)
from tests.test_approvals import make_manager  # noqa: E402
from voice_pc_agent import dispatcher as module  # noqa: E402
from voice_pc_agent.dispatcher import Dispatcher  # noqa: E402
from voice_pc_agent.policy import PolicyEngine  # noqa: E402
from voice_pc_agent.run_control import Run, current_run  # noqa: E402

STAND_IN = r'''
import json, os, sys, time
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": os.environ.get("STAND_IN_LOGIN", "claude.ai")}))
    raise SystemExit
said = sys.stdin.read()
if not said:
    raise SystemExit(3)
if "BREAK-NOW" in said and "waiting" in os.environ.get("STAND_IN", ""):
    raise SystemExit(1)
if "HANG-NOW" in said:
    time.sleep(60)
answer = f"{os.getpid()} heard {said.count('Request:')}"
print(json.dumps({"type": "result", "is_error": False, "result": answer}) if "stream-json" in sys.argv else answer)
'''


class ReadyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        script = folder / "stand_in.py"
        script.write_text(STAND_IN, encoding="utf-8")
        self.started: list = []
        self.folders: list[Path] = []
        self.login = "claude.ai"
        spawn = asyncio.create_subprocess_exec

        async def start(program, *arguments, **kwargs):
            env = {**(kwargs.pop("env") or module.os.environ), "STAND_IN_LOGIN": self.login}
            env["STAND_IN"] = "waiting" if getattr(self, "starting_early", False) else ""
            process = await spawn(sys.executable, str(script), *arguments, env=env, **kwargs)
            if arguments[:2] != ("auth", "status"):
                self.started.append(process)
                self.folders.append(Path(kwargs["cwd"]))
            return process

        self.enterContext(patch.object(module.asyncio, "create_subprocess_exec", start))
        self.enterContext(patch.object(module.shutil, "which", lambda name: name))
        self.enterContext(patch.object(module, "_GATE_TRIES", 1))
        gate = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
        self.addAsyncCleanup(gate.wait_closed)
        self.addCleanup(gate.close)
        self.gate = gate
        self.port = gate.sockets[0].getsockname()[1]
        self.dispatchers: list[Dispatcher] = []

    async def asyncTearDown(self) -> None:
        for dispatcher in self.dispatchers:
            await dispatcher.close()
        self.assertEqual([process.pid for process in self.started if psutil.pid_exists(process.pid)], [])

    def make(self, **settings) -> Dispatcher:
        settings = {"enable_gate": True, "keep_ready": True, "navigation_model": "claude", **settings}
        dispatcher = Dispatcher(
            ROOT, True, policy=PolicyEngine(), audit=None, approvals=make_manager(), gate_url=f"http://127.0.0.1:{self.port}/mcp", **settings,
        )
        self.dispatchers.append(dispatcher)
        return dispatcher

    async def settle(self, dispatcher: Dispatcher) -> None:
        await asyncio.gather(*dispatcher._background)

    async def test_a_waiting_program_answers_once_and_is_replaced(self) -> None:
        for app, chosen in (("claude", "claude"), ("pi", "codex")):
            with self.subTest(app):
                self.started.clear()
                dispatcher = self.make(navigation_model=chosen)
                await dispatcher.get_ready()
                [first] = self.started
                folder = self.folders[-1]
                self.assertEqual(await dispatcher._ask_model("one", app=app), f"{first.pid} heard 1")
                if app == "claude":
                    self.assertFalse(folder.exists())
                await self.settle(dispatcher)
                self.assertEqual(len(self.started), 2)
                self.assertEqual(await dispatcher._ask_model("two", app=app), f"{self.started[1].pid} heard 1")  # nothing of the first
                await self.settle(dispatcher)

    async def test_only_one_waits(self) -> None:
        dispatcher = self.make()
        await asyncio.gather(dispatcher.get_ready(), dispatcher.get_ready())
        self.assertEqual(len(self.started), 1)

    async def test_another_model_leaves_it_waiting(self) -> None:
        dispatcher = self.make()
        await dispatcher.get_ready()
        for ask in ({"app": "pi"}, {"local_mode": True}):
            answer = await dispatcher._ask_model("hi", **ask)
            self.assertNotIn(str(self.started[0].pid), answer)
        self.assertIs(dispatcher._ready.process, self.started[0])
        codex = self.make(navigation_model="codex")
        await codex.get_ready()
        waiting = codex._ready.process
        await codex._ask_model("hi", provider="other", model="m")
        self.assertIs(codex._ready.process, waiting)

    async def test_one_that_is_no_longer_good_is_not_used(self) -> None:
        for spoil in ("dead", "old", "yesterday"):
            with self.subTest(spoil):
                dispatcher = self.make()
                await dispatcher.get_ready()
                ready = dispatcher._ready
                if spoil == "dead":
                    ready.process.kill()
                    await ready.process.wait()
                elif spoil == "old":
                    ready.since -= module._READY_LIMIT_SEC
                else:
                    ready.day = date.today() - timedelta(days=1)
                answer = await dispatcher._ask_model("hi", app="claude")
                self.assertIn("heard 1", answer)
                self.assertNotIn(str(ready.process.pid), answer)
                self.assertIsNotNone(ready.process.returncode)
                self.assertFalse(Path(ready.folder.name).exists())

    async def test_one_that_broke_is_replaced_unless_something_was_done(self) -> None:
        for done in (False, True):
            with self.subTest(done=done):
                dispatcher = self.make()
                self.starting_early = True
                await dispatcher.get_ready()
                self.starting_early = False
                run = Run()
                run.changes = 1  # such as opening the app before the model was asked
                take = dispatcher._take_ready

                async def take_and_change(app: str):
                    ready = await take(app)
                    run.changes += done
                    return ready
                dispatcher._take_ready = take_and_change
                token = current_run.set(run)
                try:
                    with self.assertLogs(level="ERROR") if done else patch("logging.error"):
                        answer = await dispatcher._ask_model("BREAK-NOW", app="claude")
                finally:
                    current_run.reset(token)
                self.assertIn("unavailable" if done else "heard 1", answer)
                await self.settle(dispatcher)

    async def test_stop_ends_the_one_in_use(self) -> None:
        dispatcher = self.make()
        await dispatcher.get_ready()
        asking = asyncio.create_task(dispatcher._ask_model("HANG-NOW", app="claude"))
        await asyncio.sleep(0.5)
        self.assertIsNone(dispatcher._ready)
        asking.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asking
        self.assertIsNotNone(self.started[0].returncode)
        self.assertFalse(dispatcher.process_stuck)

    async def test_an_answer_given_with_the_last_steps_ends_the_program(self) -> None:
        for early in (True, False):
            dispatcher = self.make(keep_ready=early)
            await dispatcher.get_ready()
            run = Run()
            token = current_run.set(run)
            asking = asyncio.create_task(dispatcher._ask_model("HANG-NOW", app="claude"))
            current_run.reset(token)
            await asyncio.sleep(0.5)
            self.assertFalse(asking.done())
            run.answer_with("Opened it.")
            self.assertEqual(await asyncio.wait_for(asking, 5), "Opened it.")
            self.assertIsNotNone(self.started[0].returncode)
            self.assertFalse(dispatcher.process_stuck)
            await self.settle(dispatcher)
            self.assertEqual(dispatcher._ready is not None, early)  # for the next request
            await dispatcher.close()
            self.started.clear()

    async def test_closing_ends_it_and_starts_no_more(self) -> None:
        dispatcher = self.make()
        await dispatcher.get_ready()
        asking = asyncio.create_task(dispatcher._ask_model("HANG-NOW", app="claude"))
        await asyncio.sleep(0.3)
        await dispatcher.close()  # NOVA is shutting down while a request is being answered
        asking.cancel()
        await asyncio.gather(asking, return_exceptions=True)
        await dispatcher.get_ready()
        self.assertEqual(len(self.started), 1)
        other = self.make()
        await other.get_ready()
        await other.close()
        self.assertIsNotNone(self.started[-1].returncode)
        self.assertFalse(self.folders[-1].exists())

    async def test_when_none_is_started(self) -> None:
        for settings in ({"keep_ready": False}, {"enable_gate": False}, {"navigation_model": "ollama"}):
            with self.subTest(settings):
                await self.make(**settings).get_ready()
                self.assertEqual(self.started, [])
        default = Dispatcher(ROOT, True, policy=PolicyEngine(), audit=None, approvals=make_manager(), enable_gate=True)
        self.assertFalse(default.keep_ready)
        self.login = "api_key"
        await self.make().get_ready()
        self.assertEqual(self.started, [])
        self.login = "claude.ai"
        self.gate.close()
        with patch.object(module.asyncio, "sleep", lambda seconds: _now()):
            await self.make().get_ready()
        self.assertEqual(self.started, [])

    async def test_it_ends_by_itself_if_nova_is_gone(self) -> None:
        dispatcher = self.make()
        await dispatcher.get_ready()
        process = dispatcher._ready.process
        process.stdin.close()  # what Windows does when NOVA's process ends
        self.assertEqual(await asyncio.wait_for(process.wait(), 10), 3)


async def _now() -> None:
    return None


if __name__ == "__main__":
    unittest.main()
