"""Where NOVA's answer comes out: one device per conversation.

The answer now follows the channel the request arrived on -- ask through the
laptop mic and the laptop answers; ask through an Echo and that Echo answers.
Both classes below expose the SAME `async say(text) -> float` interface
MiniSpeaker (speaker.py) already had, returning roughly how many seconds of
audio was produced, so every existing call site swaps between them with no
other change.

Why this exists: the owner was hearing the same answer on two devices at
once. Confirmed in the audit log, there were four independent sources --
the wake-word pipeline's 15s "output ready" Echo ping firing alongside a
Cast answer on the Home Mini, triggers.py speaking the answer through BOTH
unconditionally, Codex calling echo_announce itself mid-turn, and Alexa's
own "On it." preceding a Cast answer somewhere else entirely. Routing by
channel removes the class of bug rather than patching each source.

Measured, and why LocalVoice is the default for PC-side channels: Echo
speech took 15-22s end to end in real recorded runs (aioamazondevices
retries against Amazon's API), while local playback is effectively instant.
The Cast path this replaces also carried mDNS discovery, an app
quit/relaunch, a PAUSED-not-PLAYING quirk and a retry wrapper on every
single response.
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
import winsound
from pathlib import Path
from uuid import uuid4

from . import echo_server
from .speaker import _audio_duration


class LocalVoice:
    """Speak through this PC's own audio output.

    SAPI only, deliberately: it is offline, has no rate limit, and produces
    WAV, which stdlib winsound can play with no new dependency. edge-tts is
    not used here even though speaker.py falls back to it -- it emits MP3
    (unplayable by winsound) and has been returning 403 on every request in
    real use, so it would only ever add a failed round trip.

    Playback is synchronous inside a worker thread, so `say()` resolves when
    the audio has ACTUALLY finished, not when it started. That is stronger
    than the Cast path it replaces, which could only estimate: the
    wake-word pipeline uses the return value to decide how much microphone
    audio to discard as self-hearing, and an exact end time makes that
    guard tighter, which matters more now that the speaker and the mic are
    the same piece of hardware.
    """

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = (cache_dir or Path("media-cache")).resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def start(self) -> None:
        """No-op: nothing to set up for local playback. Present so this is
        interchangeable with MiniSpeaker, which starts an HTTP server."""

    def stop(self) -> None:
        """No-op, for the same reason as start()."""

    async def say(self, text: str) -> float:
        if not text.strip():
            return 0.0
        path = self.cache_dir / f"{uuid4().hex}.wav"
        try:
            await asyncio.to_thread(self._synthesize, text, path)
            duration = _audio_duration(path)
            await asyncio.to_thread(self._play, path)
            return duration
        except Exception:
            # Never let a speaker failure take down the turn -- the answer
            # is already computed and logged; losing the audio is bad but
            # losing the dispatch is worse.
            logging.warning("Local playback failed for %r", text[:60], exc_info=True)
            return 0.0
        finally:
            path.unlink(missing_ok=True)

    @staticmethod
    def _synthesize(text: str, output: Path) -> None:
        """Reuses pc-agent/sapi_tts.ps1 -- the same script speaker.py's own
        SAPI fallback already shells out to, rather than a second copy of
        the same PowerShell."""
        script = Path(__file__).resolve().parents[1] / "sapi_tts.ps1"
        completed = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(script),
                "-Text", text, "-OutputPath", str(output),
            ],
            check=False, capture_output=True, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0 or not output.exists():
            raise RuntimeError(f"Windows speech synthesis failed: {completed.stderr.strip()[:200]}")

    @staticmethod
    def _play(path: Path) -> None:
        # SND_FILENAME plays a real file; without SND_ASYNC this blocks
        # until playback completes, which is exactly what makes say()'s
        # return value a true end-of-audio signal. Goes to whatever Windows
        # has set as the default output device, so the owner changes where
        # NOVA speaks from Windows' own sound settings, with no config here.
        winsound.PlaySound(str(path), winsound.SND_FILENAME)


class EchoVoice:
    """Speak through an Amazon Echo, for requests that arrived via Alexa.

    Calls echo_server.speak() in-process rather than as a gate tool call:
    this is NOVA's own orchestration choosing where to put its answer, not
    a command deciding to take an action, so it needs no policy decision
    (see notify.py for the same reasoning).

    `speak`, not `announce`: announce is the door-chime broadcast style and
    reaches every device in a multi-room group, which would put the answer
    back on more than one speaker -- the exact problem this class exists to
    end.
    """

    def __init__(self, device_name: str | None = None) -> None:
        self.device_name = (device_name or "").strip() or None

    def start(self) -> None:
        """No-op, for interchangeability with MiniSpeaker."""

    def stop(self) -> None:
        """No-op, for interchangeability with MiniSpeaker."""

    async def say(self, text: str) -> float:
        if not text.strip():
            return 0.0
        try:
            await echo_server.speak(text, self.device_name)
        except Exception:
            logging.warning("Echo playback failed for %r", text[:60], exc_info=True)
        # The Alexa API gives back no duration and no completion signal --
        # echo_server already sleeps its own flush margin before returning.
        # 0.0 means "unknown", which every caller treats as "don't try to
        # time anything against this", never as "instant".
        return 0.0
