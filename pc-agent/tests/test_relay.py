from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# __main__ imports the audio, Echo and Windows-only pieces at load time; none
# of them take part in handling relay messages. Stubbed only if missing.
for _name in (
    "sounddevice", "openwakeword", "openwakeword.model", "pysilero_vad", "faster_whisper", "pychromecast",
    "edge_tts", "zeroconf", "winsound", "aiohttp",
):
    try:
        __import__(_name)
    except Exception:
        sys.modules[_name] = MagicMock()
try:
    import aioamazondevices  # noqa: F401
except Exception:
    sys.modules["voice_pc_agent.echo_server"] = MagicMock()

from tests.test_approvals import make_manager  # noqa: E402
from voice_pc_agent.__main__ import OneVoice, RelayMessages, make_screen_check  # noqa: E402
from voice_pc_agent.config import Settings  # noqa: E402
from voice_pc_agent.dispatcher import DispatchResult  # noqa: E402
from voice_pc_agent.run_control import RunControl  # noqa: E402
from voice_pc_agent.runner import CommandRunner  # noqa: E402


class FakeSpeaker:
    def __init__(self) -> None:
        self.said: list[str] = []
        self.speaking = False
        self.overlapped = False

    async def say(self, text: str) -> float:
        self.overlapped |= self.speaking
        self.speaking = True
        await asyncio.sleep(0.02)
        self.said.append(text)
        self.speaking = False
        return 0.0


class FakeDispatcher:
    process_stuck = False
    audit = None

    def __init__(self, approvals) -> None:
        self.approvals = approvals

    def skips_queue(self, utterance: str) -> bool:
        return False

    async def handle(self, utterance, history=None, location=None) -> DispatchResult:
        if utterance == "send it":
            outcome = await self.approvals.request("click Send")
            return DispatchResult(outcome.reason, "x")
        if utterance == "wait":
            await asyncio.sleep(30)
        return DispatchResult(f"did {utterance}", "x")


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.approvals = make_manager(timeout_sec=1.0)
        self.speaker = FakeSpeaker()
        self.socket = FakeSocket()
        runner = CommandRunner(FakeDispatcher(self.approvals), self.approvals, RunControl())
        voice = OneVoice(self.speaker)
        self.messages = RelayMessages(runner, self.approvals, voice, trigger_speaker=voice)

    def receive(self, **payload) -> None:
        # What the receive loop does with each message; it must not have to wait.
        self.messages.accept(json.dumps(payload), self.socket)

    async def test_approval_arriving_mid_command_counts(self) -> None:
        self.receive(type="command", utterance="send it")
        await asyncio.sleep(0.05)
        self.receive(type="approval_decision", id=next(iter(self.approvals._pending)), approved=True)
        await self.messages.finish()
        self.assertEqual(self.speaker.said, ["approved"])
        self.assertEqual(self.socket.sent[0]["spoken"], "approved")

    async def test_stop_is_handled_mid_command(self) -> None:
        self.receive(type="command", utterance="wait")
        await asyncio.sleep(0.02)
        self.receive(type="command", utterance="stop everything")
        async with asyncio.timeout(2):
            await self.messages.finish()
        self.assertEqual(self.speaker.said, ["Stopped."])

    async def test_answers_are_spoken_one_at_a_time_and_in_order(self) -> None:
        for text in ("a", "b", "c"):
            self.receive(type="command", utterance=text)
        await self.messages.finish()
        self.assertEqual(self.speaker.said, ["did a", "did b", "did c"])
        self.assertFalse(self.speaker.overlapped)

    async def test_malformed_messages_are_ignored(self) -> None:
        for raw in ("not json", "[]", "{}", '{"type":"command"}', '{"type":"approval_decision","id":1}', '{"type":"x"}'):
            self.messages.accept(raw, self.socket)
        await self.messages.finish()
        self.assertEqual(self.speaker.said, [])


class ScreenCheckSettingTests(unittest.TestCase):
    def test_the_setting_reaches_the_check(self) -> None:
        environment = {
            "WORKER_WS_URL": "wss://example.invalid/ws", "PC_TOKEN": "x" * 24, "VOICE_WORKSPACE": str(ROOT),
        }
        for value, mode in ((None, None), ("off", None), ("log", "log"), ("on", "on")):
            extra = {} if value is None else {"SCREEN_CHECK": value}
            with patch.dict("os.environ", {**environment, **extra}, clear=True), \
                    patch("voice_pc_agent.config.load_dotenv"), patch("voice_pc_agent.__main__.Lookup") as lookup:
                screen = make_screen_check(Settings.from_environment().screen_check)
            self.assertEqual(screen.mode if screen else None, mode)
            self.assertEqual(lookup.return_value.start.called, mode is not None)


if __name__ == "__main__":
    unittest.main()
