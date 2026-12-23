from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_approvals import make_manager  # noqa: E402
from tests.test_gate_control import GateHarness  # noqa: E402
from voice_pc_agent.dispatcher import DispatchResult  # noqa: E402
from voice_pc_agent.run_control import RunControl, current_run  # noqa: E402
from voice_pc_agent.runner import RESTART_NEEDED, WAITING_FOR_APPROVAL, CommandRunner, is_stop_request  # noqa: E402


class FakeDispatcher:
    def __init__(self, approvals) -> None:
        self.approvals = approvals
        self.audit = object()
        self.log: list[str] = []
        self.run_ids: list[str] = []
        self.active = 0
        self.overlapped = False
        self.process_stuck = False
        self.release = asyncio.Event()

    def skips_queue(self, utterance: str) -> bool:
        return utterance == "what time is it"

    async def handle(self, utterance, history=None, location=None) -> DispatchResult:
        self.run_ids.append(current_run.get().id)
        if self.skips_queue(utterance):
            return DispatchResult("noon", "fast_action")
        self.active += 1
        self.overlapped |= self.active > 1
        self.log.append(utterance)
        try:
            if utterance == "crash":
                raise RuntimeError("boom")
            if utterance == "wait":
                current_run.get().note_started("spotify")
                await self.release.wait()
            if utterance == "ask":
                outcome = await self.approvals.request("x")
                return DispatchResult(outcome.reason, "x")
            await asyncio.sleep(0.01)
            return DispatchResult(f"did {utterance}", "x")
        finally:
            self.active -= 1


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.approvals = make_manager()
        self.dispatcher = FakeDispatcher(self.approvals)
        self.control = RunControl()
        self.runner = CommandRunner(self.dispatcher, self.approvals, self.control)

    async def start(self, utterance: str, **kwargs) -> asyncio.Task:
        task = asyncio.create_task(self.runner.handle(utterance, **kwargs))
        await asyncio.sleep(0.02)
        return task

    async def test_commands_never_overlap_and_keep_order(self) -> None:
        results = await asyncio.gather(*(self.runner.handle(str(i)) for i in range(4)))
        self.assertEqual([result.spoken for result in results], ["did 0", "did 1", "did 2", "did 3"])
        self.assertEqual(self.dispatcher.log, ["0", "1", "2", "3"])
        self.assertFalse(self.dispatcher.overlapped)

    async def test_time_skips_the_queue(self) -> None:
        waiting = await self.start("wait")
        self.assertEqual((await self.runner.handle("what time is it")).spoken, "noon")
        self.dispatcher.release.set()
        await waiting

    async def test_every_command_has_its_own_id(self) -> None:
        for utterance in ("what time is it", "what time is it", "next"):
            await self.runner.handle(utterance)
        self.assertEqual(len(set(self.dispatcher.run_ids)), 3)
        self.assertIsNone(current_run.get())

    async def test_shutting_down_starts_nothing_new(self) -> None:
        waiting = await self.start("wait")
        queued = await self.start("next")
        self.runner.shut_down()
        waiting.cancel()
        self.assertEqual((await queued).category, "stopped")
        self.assertEqual((await self.runner.handle("later")).category, "stopped")
        self.assertEqual(self.dispatcher.log, ["wait"])

    async def test_says_it_is_waiting_for_approval(self) -> None:
        said: list[str] = []

        async def say_now(text: str) -> float:
            said.append(text)
            return 0.0

        asking = await self.start("ask")
        queued = await self.start("next", say_now=say_now)
        self.assertEqual(said, [WAITING_FOR_APPROVAL])
        self.approvals.resolve(next(iter(self.approvals._pending)), True)
        self.assertEqual((await asking).spoken, "approved")
        self.assertEqual((await queued).spoken, "did next")

    async def test_stop_ends_the_command_and_names_what_it_started(self) -> None:
        waiting = await self.start("wait")
        self.assertEqual(await self.runner.stop(), "Stopped. Spotify may still be running.")
        self.assertEqual(await waiting, DispatchResult("", "stopped"))
        self.assertIsNone(self.control.current)
        self.assertEqual((await self.runner.handle("next")).spoken, "did next")
        self.assertIsNone(self.control.closed_reason)

    async def test_stop_denies_a_pending_approval(self) -> None:
        asking = await self.start("ask")
        self.assertEqual(await self.runner.stop(), "Stopped.")
        self.assertEqual((await asking).category, "stopped")
        self.assertFalse(self.approvals.waiting)

    async def test_stop_clears_waiting_commands(self) -> None:
        waiting = await self.start("wait")
        queued = await self.start("next")
        await self.runner.stop()
        await waiting
        self.assertEqual((await queued).category, "stopped")
        self.assertEqual(self.dispatcher.log, ["wait"])

    async def test_command_right_after_stop_runs(self) -> None:
        waiting = await self.start("wait")
        stopping = asyncio.create_task(self.runner.stop())
        await asyncio.sleep(0)
        following = asyncio.create_task(self.runner.handle("next"))
        await stopping
        await waiting
        self.assertEqual((await following).spoken, "did next")

    async def test_spoken_stop_uses_the_same_path(self) -> None:
        waiting = await self.start("wait")
        result = await self.runner.handle("Stop everything.")
        self.assertTrue(result.spoken.startswith("Stopped."))
        await waiting

    async def test_stop_with_nothing_running(self) -> None:
        self.assertEqual(await self.runner.stop(), "Nothing is running.")
        self.assertEqual((await self.runner.handle("next")).spoken, "did next")

    async def test_unconfirmed_stop_keeps_the_gate_closed(self) -> None:
        waiting = await self.start("wait")
        self.dispatcher.process_stuck = True
        self.assertIn(RESTART_NEEDED, await self.runner.stop())
        await waiting
        self.assertIsNotNone(self.control.closed_reason)
        self.assertEqual((await self.runner.handle("next")).spoken, RESTART_NEEDED)
        self.assertEqual((await self.runner.handle("what time is it")).spoken, "noon")

    async def test_stuck_process_after_a_timeout_also_closes_the_gate(self) -> None:
        self.dispatcher.process_stuck = True
        await self.runner.handle("next")
        self.assertIsNotNone(self.control.closed_reason)

    async def test_a_crash_does_not_block_the_next_command(self) -> None:
        with self.assertRaises(RuntimeError):
            await self.runner.handle("crash")
        self.assertEqual((await self.runner.handle("next")).spoken, "did next")

    async def test_stop_and_the_real_gate(self) -> None:
        """Gate calls arrive over HTTP in tasks of their own, so cancelling the
        command does not cancel them."""
        with tempfile.TemporaryDirectory() as directory:
            gate = GateHarness(directory)
            calls: list[asyncio.Task] = []
            pending_after_stop: list[bool] = []
            under_way = asyncio.Event()

            def call(name: str, **arguments) -> None:
                calls.append(asyncio.create_task(gate.call(name, arguments)))

            async def handle(utterance, history=None, location=None) -> DispatchResult:
                call("desktop-commander_start_process", command="x")
                await gate_waits()
                if utterance == "ends by itself":
                    return DispatchResult("done", "x")
                try:
                    under_way.set()
                    await asyncio.sleep(30)
                finally:  # the model is being ended, but gets one more call out
                    await asyncio.sleep(0.05)
                    pending_after_stop.append(gate.approvals.waiting)
                    call("nova-actions_get_time")
                    await asyncio.wait(calls)

            async def gate_waits() -> None:
                async with asyncio.timeout(3):
                    while not gate.approvals.waiting:
                        await asyncio.sleep(0.01)

            self.dispatcher.handle = handle
            runner = CommandRunner(self.dispatcher, gate.approvals, gate.control)

            async with asyncio.timeout(5):
                await runner.handle("ends by itself")
                self.assertTrue((await calls[0]).is_error)

                command = asyncio.create_task(runner.handle("long"))
                await under_way.wait()
                self.assertEqual(await runner.stop(), "Stopped.")
                await command
            self.assertEqual(pending_after_stop, [False])
            self.assertTrue(all(one.result().is_error for one in calls))
            self.assertEqual(gate.ran, [])

    def test_stop_phrases(self) -> None:
        for text in ("stop", "Stop.", "cancel", "stop everything", "please cancel everything!", " STOP  everything "):
            self.assertTrue(is_stop_request(text), text)
        for text in ("stop the music", "cancel my meeting", "don't stop", "", "everything"):
            self.assertFalse(is_stop_request(text), text)


if __name__ == "__main__":
    unittest.main()
