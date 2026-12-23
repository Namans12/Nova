"""What the wake word and the scheduler do once a command has been stopped."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tests.test_relay  # noqa: E402, F401  (stubs the audio packages if missing)
from voice_pc_agent import triggers, wakeword  # noqa: E402
from voice_pc_agent.dispatcher import DispatchResult  # noqa: E402


class FakeSpeaker:
    def __init__(self) -> None:
        self.said: list[str] = []

    async def say(self, text: str) -> float:
        self.said.append(text)
        return 0.0


class FakeRunner:
    audit = None

    def __init__(self, results: dict[str, DispatchResult]) -> None:
        self.results = results
        self.handled: list[str] = []

    async def handle(self, utterance, history=None, location=None, *, say_now=None, from_owner=True) -> DispatchResult:
        self.handled.append(utterance)
        return self.results.get(utterance, DispatchResult("done", "x"))


class WakeWordTests(unittest.IsolatedAsyncioTestCase):
    async def listen(self, result: DispatchResult) -> bool:
        scores = iter([1.0, 0.0])
        pipeline = object.__new__(wakeword.LocalWakeWordPipeline)
        pipeline._vad = SimpleNamespace(reset=lambda: None, process_chunk=lambda chunk: next(scores))
        pipeline._transcribe = lambda audio: "do it"
        pipeline._dispatcher = FakeRunner({"do it": result})
        pipeline._speaker = self.speaker = FakeSpeaker()
        pipeline._history = self.history = []
        pipeline._recording_queue = asyncio.Queue()
        self.alerts = 0

        async def notify() -> None:
            self.alerts += 1

        pipeline._notify_output_ready = notify
        for _ in range(2):
            pipeline._recording_queue.put_nowait(b"\0" * 32000)  # one second each
        threshold = wakeword._SLOW_DISPATCH_NOTIFY_THRESHOLD_SEC
        wakeword._SLOW_DISPATCH_NOTIFY_THRESHOLD_SEC = 0.0
        self.addCleanup(setattr, wakeword, "_SLOW_DISPATCH_NOTIFY_THRESHOLD_SEC", threshold)
        return await pipeline._listen_and_dispatch(3.0)

    async def test_an_answer_keeps_the_conversation_open(self) -> None:
        self.assertTrue(await self.listen(DispatchResult("noon", "x")))
        self.assertEqual((self.speaker.said, self.alerts), (["noon"], 1))

    async def test_a_stopped_command_ends_the_conversation(self) -> None:
        # Otherwise the microphone hears NOVA say "Stopped." and obeys it.
        self.assertFalse(await self.listen(DispatchResult("", "stopped")))
        self.assertEqual((self.speaker.said, self.alerts, self.history), ([], 0, []))

    async def test_a_spoken_stop_is_answered(self) -> None:
        self.assertFalse(await self.listen(DispatchResult("Stopped.", "stopped")))
        self.assertEqual((self.speaker.said, self.alerts), (["Stopped."], 0))


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def fire(self, results: dict[str, DispatchResult]) -> tuple[list[str], list[int]]:
        due = [SimpleNamespace(id=n, name=f"job {n}", message=f"job {n}", cron_expr="* * * * *") for n in (1, 2, 3)]
        fired: list[int] = []
        polled = asyncio.Event()

        class Store:
            async def due_schedule_triggers(self, now):
                if polled.is_set():
                    done.set()
                    return []
                polled.set()
                return due

            async def mark_fired(self, trigger_id, now, cron_expr):
                fired.append(trigger_id)

        done = asyncio.Event()
        runner = FakeRunner(results)

        async def no_alert(*args, **kwargs) -> None:
            return None

        original, triggers.send_away_alert = triggers.send_away_alert, no_alert
        self.addCleanup(setattr, triggers, "send_away_alert", original)
        scheduler = asyncio.create_task(
            triggers.TriggerScheduler(Store(), runner, FakeSpeaker(), poll_interval_sec=0.01).run()
        )
        async with asyncio.timeout(3):
            await done.wait()
        scheduler.cancel()
        return runner.handled, fired

    async def test_all_due_schedules_run(self) -> None:
        self.assertEqual(await self.fire({}), (["job 1", "job 2", "job 3"], [1, 2, 3]))

    async def test_stop_also_drops_schedules_due_at_the_same_time(self) -> None:
        handled, fired = await self.fire({"job 1": DispatchResult("", "stopped")})
        self.assertEqual(handled, ["job 1"])
        self.assertEqual(fired, [1, 2, 3])  # skipped until next time, not run 30 seconds later


if __name__ == "__main__":
    unittest.main()
