"""No real process is ended here: psutil and the `pi` process are fakes.
Ending the real pi.CMD tree is on docs/windows-checklist-part-1.md."""
from __future__ import annotations

import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_approvals import make_manager  # noqa: E402
from voice_pc_agent.dispatcher import Dispatcher  # noqa: E402
from voice_pc_agent.policy import PolicyEngine  # noqa: E402
from voice_pc_agent.process_tree import kill_tree  # noqa: E402

_ME = os.getpid()


class FakeSystem:
    """A made-up process table standing in for psutil.Process."""

    def __init__(self, parents: dict[int, int], *, unkillable: set[int] = frozenset()) -> None:
        self.parents = dict(parents)
        self.unkillable = unkillable
        self.killed: list[int] = []
        self.suspended: list[int] = []
        self.spawn_on_first_look: dict[int, int] = {}

    def process(self, pid: int) -> FakeProc:
        if pid not in self.parents:
            raise psutil.NoSuchProcess(pid)
        return FakeProc(self, pid)


class FakeProc:
    def __init__(self, system: FakeSystem, pid: int) -> None:
        self.system, self.pid = system, pid

    def __eq__(self, other) -> bool:
        return self.pid == other.pid

    def __hash__(self) -> int:
        return hash(self.pid)

    def ppid(self) -> int:
        return self.system.parents[self.pid]

    def children(self, recursive: bool = False) -> list[FakeProc]:
        found, frontier = [], [self.pid]
        while frontier:
            parent = frontier.pop()
            for pid, ppid in list(self.system.parents.items()):
                if ppid == parent:
                    found.append(FakeProc(self.system, pid))
                    frontier.append(pid)
        # A child that starts between looking and killing.
        self.system.parents.update(self.system.spawn_on_first_look)
        self.system.spawn_on_first_look = {}
        return found

    def suspend(self) -> None:
        self.system.suspended.append(self.pid)

    def kill(self) -> None:
        if self.pid in self.system.unkillable:
            raise psutil.AccessDenied(self.pid)
        self.system.killed.append(self.pid)
        self.system.parents.pop(self.pid, None)

    def is_running(self) -> bool:
        return self.pid in self.system.parents

    def status(self) -> str:
        return psutil.STATUS_RUNNING


class KillTreeTests(unittest.TestCase):
    def kill(self, system: FakeSystem, pid: int) -> bool:
        with patch("voice_pc_agent.process_tree.psutil.Process", system.process):
            return kill_tree(pid, timeout=0.2)

    def test_wrapper_child_and_grandchild_are_all_ended(self) -> None:
        system = FakeSystem({500: _ME, 501: 500, 502: 501, 900: _ME, 901: 900})
        self.assertTrue(self.kill(system, 500))
        self.assertEqual(sorted(system.killed), [500, 501, 502])

    def test_child_started_meanwhile_is_ended_too(self) -> None:
        system = FakeSystem({500: _ME, 501: 500})
        system.spawn_on_first_look = {502: 501}
        self.assertTrue(self.kill(system, 500))
        self.assertEqual(sorted(system.suspended), [500, 501, 502])  # paused, so nothing else can start
        self.assertEqual(sorted(system.killed), [500, 501, 502])

    def test_survivor_is_reported(self) -> None:
        system = FakeSystem({500: _ME, 501: 500}, unkillable={501})
        self.assertFalse(self.kill(system, 500))

    def test_already_gone_counts_as_gone(self) -> None:
        self.assertTrue(self.kill(FakeSystem({}), 500))

    def test_only_a_process_nova_started_can_be_ended(self) -> None:
        # 0, 1 and 4 are the system's own on macOS, Linux and Windows.
        system = FakeSystem({0: 0, 1: 0, 4: 0, _ME: 1, 700: 1, 701: 700})
        for pid in (-1, 0, 1, 4, _ME, 700, 701):
            self.assertFalse(self.kill(system, pid), pid)
        self.assertEqual(system.killed, [])


class FakePi:
    """Stands in for the asyncio subprocess running `pi`."""

    pid = 500

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.ended = asyncio.Event()

    def finish(self, returncode: int) -> None:
        self.returncode = returncode
        self.ended.set()

    async def communicate(self, data: bytes | None = None) -> tuple[bytes, bytes]:
        await self.ended.wait()
        return b"done", b""

    async def wait(self) -> int:
        await self.ended.wait()
        return self.returncode


class PiRunTests(unittest.IsolatedAsyncioTestCase):
    def make(self, *, limit: float, kill_works: bool = True) -> Dispatcher:
        self.approvals = make_manager()
        self.pi = FakePi()
        self.commands: list[tuple] = []
        self.kills: list[int] = []
        self.launch_delay = 0.0

        async def spawn(*args, **kwargs):
            self.commands.append(args)
            await asyncio.sleep(self.launch_delay)
            return self.pi

        loop = asyncio.get_running_loop()

        self.kill_delay = 0.0

        def fake_kill(pid: int) -> bool:
            self.kills.append(pid)
            time.sleep(self.kill_delay)
            if kill_works:
                loop.call_soon_threadsafe(self.pi.finish, 1)
            return kill_works

        for target, value in (
            ("voice_pc_agent.dispatcher.shutil.which", lambda name: "pi"),
            ("voice_pc_agent.dispatcher.asyncio.create_subprocess_exec", spawn),
            ("voice_pc_agent.dispatcher.kill_tree", fake_kill),
            ("voice_pc_agent.dispatcher.RUN_LIMIT_SEC", limit),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return Dispatcher(
            ROOT, True, policy=PolicyEngine(), audit=None, approvals=self.approvals, enable_gate=True,
        )

    async def test_approval_wait_does_not_count_towards_the_limit(self) -> None:
        dispatcher = self.make(limit=0.3)
        waiting = asyncio.create_task(self.approvals.request("x"))
        loop = asyncio.get_running_loop()
        loop.call_later(0.6, self.approvals.deny_all, "test")
        loop.call_later(0.7, self.pi.finish, 0)
        self.assertEqual(await dispatcher._ask_model("hello"), "done")
        self.assertEqual(self.kills, [])
        await waiting

    async def test_run_limit_still_applies(self) -> None:
        dispatcher = self.make(limit=0.1)
        self.assertEqual(await dispatcher._ask_model("hello"), "Codex did not finish in time.")
        self.assertEqual(self.kills, [500])
        self.assertFalse(dispatcher.process_stuck)

    async def test_cancelling_a_run_ends_its_process(self) -> None:
        dispatcher = self.make(limit=30)
        run = asyncio.create_task(dispatcher._ask_model("hello"))
        await asyncio.sleep(0.02)
        run.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await run
        self.assertEqual(self.kills, [500])

    async def test_cancelling_during_launch_ends_its_process(self) -> None:
        dispatcher = self.make(limit=30)
        self.launch_delay = 0.05
        run = asyncio.create_task(dispatcher._ask_model("hello"))
        await asyncio.sleep(0.01)
        run.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await run
        self.assertEqual(self.kills, [500])

    async def test_a_kill_that_cannot_be_confirmed_is_reported(self) -> None:
        dispatcher = self.make(limit=0.1, kill_works=False)
        async with asyncio.timeout(3):
            await dispatcher._ask_model("hello")
        self.assertTrue(dispatcher.process_stuck)

    async def test_stop_while_the_process_is_ending_still_reports_failure(self) -> None:
        dispatcher = self.make(limit=0.05, kill_works=False)
        self.kill_delay = 0.2
        run = asyncio.create_task(dispatcher._ask_model("hello"))
        async with asyncio.timeout(3):
            while not self.kills:
                await asyncio.sleep(0.01)
        run.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await run
        self.assertTrue(dispatcher.process_stuck)

    async def test_pi_builtin_file_tools_are_not_offered(self) -> None:
        dispatcher = self.make(limit=10)
        self.pi.finish(0)
        await dispatcher._ask_model("hello")
        arguments = self.commands[0]
        offered = arguments[arguments.index("--tools") + 1].split(",")
        self.assertTrue(all(name.startswith("mcp_nova_gate_") for name in offered), offered[:4])


if __name__ == "__main__":
    unittest.main()
