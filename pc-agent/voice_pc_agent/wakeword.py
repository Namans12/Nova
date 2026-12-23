"""Local wake-word pipeline (task #17): an always-on voice channel that
listens through this PC's own microphone, entirely separate from and
bypassing Alexa/the Cloudflare Worker. Real Jarvis-style back-and-forth
needs this -- the Echo platform has no open channel (spec.md section 3),
only ~8s turns triggered by a cloud round trip.

Pipeline: mic -> openWakeWord (wake-word detection) -> pysilero-vad
(end-of-utterance detection once the wake word fires) -> faster-whisper
(local STT) -> the SAME Dispatcher.handle() every Alexa command already
goes through -> speak -> listen again for a follow-up, no wake word needed,
until the user stops talking.

That last step is what makes this a conversation rather than a sequence of
isolated commands, and it's the reason this channel exists at all: the Echo
platform cannot do it. Two things had to be true first -- turns carry
history into the next dispatch (self._history), and audio captured while
NOVA is talking gets discarded, or the mic hears NOVA's own answer through
the speaker and dispatches it right back (see _discard_pending_audio). That last step is deliberate, not incidental: this channel
gets the exact same tier/audit/approval behavior as every other voice
channel in this project for free, because Dispatcher is the one thing every
channel shares, by construction.

Deliberately does NOT treat this channel as Origin.LOCAL ("physically at
the PC" trust) even though the microphone is physically attached to the PC
-- Tier 2 stays denied-over-voice here exactly like it is for Alexa, since
anyone in earshot of the mic can trigger it, the same threat model as a
person in the room with an Echo. A future, deliberate decision to loosen
this for genuinely in-person confirmation would need real speaker
verification first, which this module does not attempt.

Single-consumer design, deliberately: only run()'s own loop ever reads from
self._audio_queue (fed by the mic callback thread). It's the sole router --
while idle, chunks go to wake-word detection; while a dispatch is in
flight, chunks are forwarded into that dispatch's own asyncio.Queue instead.
Found live why this matters: an earlier version let a spawned dispatch task
read directly from self._audio_queue while run()'s loop kept reading from
it too -- two concurrent consumers on one queue.Queue silently split the
utterance's audio between them, and separately, the version before *that*
(no concurrency at all) blocked run()'s own loop for the full duration of
a slow Codex call, which showed up as real driver-level "input overflow"
warnings and let a second "Nova" retry spawn a second, fully independent
Codex/Pi/gate session competing with the first for the same resources.
"""
from __future__ import annotations

import asyncio
import logging
import queue
import time
from collections import deque
from pathlib import Path

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel
from openwakeword.model import Model as WakeWordModel
from pysilero_vad import SileroVoiceActivityDetector

from .notify import send_away_alert
from .runner import CommandRunner
from .speaker import MiniSpeaker

_SAMPLE_RATE = 16000
_VAD_CHUNK_SAMPLES = 512  # pysilero-vad's own native chunk size (32ms @ 16kHz) -- verified live, v.chunk_samples()
_WAKEWORD_CHUNK_SAMPLES = 1280  # openWakeWord's expected frame size (80ms @ 16kHz)
_MAX_LISTEN_SECONDS = 8.0  # matches Alexa's own ~8s session window, for consistency across channels
_LEADING_SILENCE_TIMEOUT_SEC = 3.0  # give up if nothing is said this long after the wake word fires
_TRAILING_SILENCE_SEC = 0.8  # this much continuous non-speech after speech began ends the utterance
_SPEECH_VAD_SCORE = 0.5

# Conversation mode: after NOVA answers, keep listening this long for a
# follow-up WITHOUT needing the wake word again. Longer than the
# post-wake-word window because the user is now reacting to an answer they
# just heard rather than having deliberately triggered a turn.
_FOLLOWUP_SILENCE_TIMEOUT_SEC = 6.0
# Backstop against a runaway conversation in a noisy room (a TV, a podcast):
# each follow-up needs real VAD-detected speech, so silence ends it
# naturally, but continuous background speech otherwise could keep the loop
# alive indefinitely, dispatching garbage. Tier gating still bounds what any
# individual turn can DO -- this bounds how many turns can happen unattended.
_MAX_FOLLOWUP_TURNS = 8
# Extra margin after NOVA's own audio finishes before the mic is trusted
# again -- covers Cast-reported durations being slightly short and the
# speaker's own room echo.
_SELF_HEARING_MARGIN_SEC = 0.7
_HISTORY_TURNS = 6  # how much conversation to carry into the next Codex call

# "On output it triggers that your output is here so if I am busy doing
# something else -- I can go and check it" (the owner's own words). A
# Codex round trip crossing this threshold is treated as "long enough that
# the owner may have walked away" -- fires a short Echo announcement
# BEFORE the full spoken answer plays on the Cast speaker, so a ping is
# audible from another room even if the answer itself only plays in this
# one. Fast paths (nova-actions_* tools, denials, rejections) never
# realistically cross this, so no category check is needed -- the
# threshold alone selects for slow Codex calls.
_SLOW_DISPATCH_NOTIFY_THRESHOLD_SEC = 15.0


class LocalWakeWordPipeline:
    def __init__(
        self,
        dispatcher: CommandRunner,
        speaker: MiniSpeaker,
        *,
        wakeword_model_path: str,
        wakeword_name: str,
        threshold: float,
        whisper_model: str,
        whisper_device: str,
        whisper_compute_type: str,
        approvals=None,
        echo_device_name: str | None = None,
    ) -> None:
        self._dispatcher = dispatcher
        # `speaker` is this channel's own voice -- a LocalVoice, so answers
        # to something said at this machine come out of this machine. Any
        # object with MiniSpeaker's async say(text) -> float works.
        self._speaker = speaker
        self._wakeword_name = wakeword_name
        self._threshold = threshold
        # Only used for the away-alert when a dispatch runs long (see
        # _notify_output_ready); the answer never goes through these.
        self._approvals = approvals
        self._echo_device_name = echo_device_name
        # download_models() fetches the shared melspectrogram/embedding
        # feature extractors -- required even for a custom model, since
        # they aren't bundled in the pip package. Undocumented in the
        # README; confirmed via openWakeWord's own GitHub issues #187/#144/
        # #200/#211, all describing this exact missing-file failure mode.
        import openwakeword

        openwakeword.utils.download_models()
        self._wakeword = WakeWordModel(wakeword_models=[wakeword_model_path], inference_framework="onnx")
        self._vad = SileroVoiceActivityDetector()
        self._whisper = WhisperModel(whisper_model, device=whisper_device, compute_type=whisper_compute_type)
        # Thread-safe, fed by the mic callback thread -- run()'s loop is the
        # ONLY reader. A recording in progress gets its audio via
        # _recording_queue instead (see class docstring for why routing
        # through one consumer, rather than letting two coroutines read
        # self._audio_queue concurrently, is load-bearing here).
        self._audio_queue: queue.Queue[bytes] = queue.Queue()
        self._recording_queue: asyncio.Queue[bytes] | None = None
        self._busy = False
        self._active_task: asyncio.Task | None = None
        # This channel's own short-term memory. The Alexa path gets history
        # from the Worker's Durable Object (worker/src/index.ts's `turns`
        # table); the local mic path never touches the Worker at all, so
        # without this it re-entered every single utterance with a blank
        # slate -- "open it" or "what about tomorrow" could not possibly
        # work. Bounded, in-memory, and deliberately NOT persisted across a
        # restart: same statelessness the rest of the PC agent has.
        self._history: deque[dict[str, str]] = deque(maxlen=_HISTORY_TURNS)

    def _on_audio(self, indata, frames, time_info, status) -> None:
        # Runs on PortAudio's own callback thread, never the asyncio loop.
        # bytes(indata) is exactly frames*2 bytes for mono int16 -- verified
        # live (1024 bytes for a 512-sample block), matches pysilero-vad's
        # chunk_bytes() exactly, so no reshaping is needed downstream.
        if status:
            logging.warning("Local wake-word mic input status: %s", status)
        self._audio_queue.put(bytes(indata))

    async def run(self) -> None:
        stream = sd.InputStream(
            samplerate=_SAMPLE_RATE, channels=1, dtype="int16",
            blocksize=_VAD_CHUNK_SAMPLES, callback=self._on_audio,
        )
        device_name = sd.query_devices(kind="input")["name"]
        logging.info("Local wake-word pipeline listening for %r on mic %r", self._wakeword_name, device_name)
        with stream:
            wakeword_buffer = bytearray()
            while True:
                # Bounded so this loop stays responsive to task cancellation
                # at shutdown, and so it's never blocked long enough for the
                # mic callback thread's own buffer to overflow -- this loop
                # must keep draining self._audio_queue continuously, in
                # every state (idle or mid-dispatch), which is exactly what
                # broke before this was a single always-running consumer.
                try:
                    chunk = await asyncio.to_thread(self._audio_queue.get, timeout=0.5)
                except queue.Empty:
                    continue

                if self._recording_queue is not None:
                    # A dispatch is actively recording an utterance --
                    # forward it there instead of running wake-word
                    # detection on it. put_nowait is safe: this queue is
                    # unbounded, and the consumer (_listen_and_dispatch, a
                    # sibling coroutine on this same event loop) reads
                    # continuously.
                    self._recording_queue.put_nowait(chunk)
                    continue

                wakeword_buffer += chunk
                frame_bytes_needed = _WAKEWORD_CHUNK_SAMPLES * 2
                while len(wakeword_buffer) >= frame_bytes_needed:
                    frame_bytes = bytes(wakeword_buffer[:frame_bytes_needed])
                    del wakeword_buffer[:frame_bytes_needed]
                    frame = np.frombuffer(frame_bytes, dtype=np.int16)
                    predictions = self._wakeword.predict(frame)
                    score = predictions.get(self._wakeword_name, 0.0)
                    if score >= self._threshold:
                        self._wakeword.reset()
                        wakeword_buffer.clear()
                        if self._busy:
                            # Should be unreachable in practice (busy state
                            # means self._recording_queue is set, which
                            # already diverts chunks above before they ever
                            # reach wake-word detection) -- kept as a
                            # defensive fallback, not the primary guard.
                            logging.info(
                                "Wake word %r detected (score=%.2f) but a previous command is "
                                "still being handled -- ignoring this trigger",
                                self._wakeword_name, score,
                            )
                            break
                        logging.info("Wake word %r detected (score=%.2f)", self._wakeword_name, score)
                        self._busy = True
                        self._recording_queue = asyncio.Queue()
                        self._active_task = asyncio.create_task(self._run_dispatch())
                        break  # any remainder in wakeword_buffer belongs to the recording now, not wake-word detection

    async def _run_dispatch(self) -> None:
        """One wake word opens a CONVERSATION, not a single turn.

        After each answer, keep listening for a follow-up without requiring
        the wake word again -- saying "Nova" before every sentence is the
        single biggest reason this channel didn't feel conversational. The
        loop ends on its own the moment the user stops talking.
        """
        try:
            turns = 0
            leading_timeout = _LEADING_SILENCE_TIMEOUT_SEC
            while await self._listen_and_dispatch(leading_timeout):
                turns += 1
                if turns >= _MAX_FOLLOWUP_TURNS:
                    logging.info(
                        "Reached %d consecutive turns without a wake word -- ending the conversation "
                        "and going back to listening for %r",
                        _MAX_FOLLOWUP_TURNS, self._wakeword_name,
                    )
                    break
                leading_timeout = _FOLLOWUP_SILENCE_TIMEOUT_SEC
        except Exception:
            logging.exception("Local wake-word dispatch failed")
        finally:
            self._busy = False
            self._recording_queue = None

    async def _listen_and_dispatch(self, leading_timeout: float) -> bool:
        """Record one utterance, dispatch it, speak the answer.

        Returns True if the user actually spoke (so a follow-up window is
        worth opening), False if the window elapsed in silence.
        """
        self._vad.reset()
        utterance = bytearray()
        heard_speech = False
        silence_since_speech = 0.0
        started_at = time.monotonic()
        assert self._recording_queue is not None
        recording_queue = self._recording_queue
        while True:
            elapsed = time.monotonic() - started_at
            if elapsed > _MAX_LISTEN_SECONDS:
                break
            if not heard_speech and elapsed > leading_timeout:
                logging.info("Nothing said in %.0fs -- back to listening for the wake word", leading_timeout)
                return False
            try:
                # A native asyncio.Queue this time, not queue.Queue -- both
                # the producer (run()'s loop) and this consumer are
                # coroutines on the same event loop, so there's no thread
                # boundary here and no thread-leak risk from wrapping this
                # get() in asyncio.wait_for() (that risk was specific to
                # asyncio.to_thread-wrapped *blocking* calls -- see the
                # queue.Queue reasoning still used in run()'s own loop above).
                chunk = await asyncio.wait_for(recording_queue.get(), timeout=0.5)
            except TimeoutError:
                continue
            utterance += chunk
            score = self._vad.process_chunk(chunk)
            chunk_seconds = len(chunk) / 2 / _SAMPLE_RATE
            if score >= _SPEECH_VAD_SCORE:
                heard_speech = True
                silence_since_speech = 0.0
            elif heard_speech:
                silence_since_speech += chunk_seconds
                if silence_since_speech >= _TRAILING_SILENCE_SEC:
                    break

        if not heard_speech:
            return False

        text = await asyncio.to_thread(self._transcribe, bytes(utterance))
        if not text:
            logging.info("Local wake-word utterance produced no transcribable speech")
            # The user clearly said SOMETHING (VAD fired) -- keep the
            # conversation open so they can just repeat themselves instead
            # of having to say the wake word again.
            await self._discard_pending_audio(0.0)
            return True

        logging.info("Local wake-word command: %r", text)
        dispatch_started_at = time.monotonic()
        result = await self._dispatcher.handle(text, history=list(self._history), say_now=self._speaker.say)
        if result.category == "stopped":
            # No follow-up window: after the stop hotkey the PC says "Stopped."
            # out loud, and the microphone would take that as a new command.
            if result.spoken:
                await self._speaker.say(result.spoken)
            return False
        if time.monotonic() - dispatch_started_at >= _SLOW_DISPATCH_NOTIFY_THRESHOLD_SEC:
            await self._notify_output_ready()
        spoken_seconds = await self._speaker.say(result.spoken)
        self._history.append({"utterance": text, "spoken": result.spoken})
        await self._discard_pending_audio(spoken_seconds)
        if result.took_real_action:
            # Found live: "Open Spotify and play animals" kept Spotify
            # playing music through the PC's OWN speakers well after NOVA's
            # spoken confirmation ended -- _discard_pending_audio only knows
            # about the confirmation's own duration, not an arbitrary
            # side-effect the dispatched action started. The mic then heard
            # that music during the follow-up window and dispatched a
            # transcription of it ("Noah?") as a bogus second command. There
            # is no general way to know in advance whether an action started
            # something that keeps making sound, so the safe default is: no
            # blind follow-up window after a turn that touched a real
            # upstream tool. The wake word is required again.
            logging.info(
                "This turn invoked a real gate tool -- ending the conversation instead of "
                "opening a follow-up window, since it may have started something (media, a "
                "process) that keeps making sound"
            )
            return False
        return True

    async def _notify_output_ready(self) -> None:
        """Best-effort "your answer is ready" heads-up, fired the moment a
        slow round trip finishes -- to the phone AND the Echo, since the
        whole premise is that the owner walked away from this machine.

        The answer itself is NOT in this message and never should be: it is
        spoken on self._speaker (the laptop) right after. See notify.py for
        why this is an in-process call rather than a gate tool call, and why
        it can never break the actual turn."""
        await send_away_alert(
            self._dispatcher.audit,
            "Your NOVA request is ready.",
            approvals=self._approvals,
            echo_device_name=self._echo_device_name,
            action="echo_announce_output_ready",
        )

    async def _discard_pending_audio(self, spoken_seconds: float) -> None:
        """Throw away everything the mic picked up while NOVA was talking.

        say() returns when playback STARTS, not when it ends, so without
        this the follow-up window would open mid-sentence and the mic would
        hear NOVA's own voice through the speaker as the user's next
        command -- the pipeline would cheerfully transcribe its own answer
        and dispatch it. run()'s loop keeps feeding _recording_queue the
        whole time (that's what stops the mic buffer overflowing), so the
        audio to discard is sitting right there.
        """
        if spoken_seconds > 0:
            await asyncio.sleep(spoken_seconds + _SELF_HEARING_MARGIN_SEC)
        recording_queue = self._recording_queue
        if recording_queue is None:
            return
        dropped = 0
        while True:
            try:
                recording_queue.get_nowait()
                dropped += 1
            except asyncio.QueueEmpty:
                break
        if dropped:
            logging.debug("Discarded %d mic chunks captured while speaking", dropped)

    def _transcribe(self, raw_audio: bytes) -> str:
        # Runs inside asyncio.to_thread -- transcribe() itself returns a lazy
        # generator immediately; the actual blocking computation happens
        # while iterating it, so both the call AND the iteration must be
        # off the event loop, not just the call.
        audio_i16 = np.frombuffer(raw_audio, dtype=np.int16)
        audio_f32 = audio_i16.astype(np.float32) / 32768.0
        segments, _ = self._whisper.transcribe(audio_f32, language="en", beam_size=1)
        return " ".join(segment.text for segment in segments).strip()


def resolve_wakeword_model(configured_path: str, fallback_name: str) -> tuple[str, str]:
    """Returns (model_path_or_name, wakeword_name_key). If the configured
    custom model file doesn't exist yet (e.g. "Nova" hasn't finished
    training in Colab), falls back to one of openWakeWord's bundled
    pretrained models so the pipeline is testable immediately -- swapping
    in the real trained model later needs no code or config change, just
    dropping the file at the configured path."""
    path = Path(configured_path)
    if path.is_file():
        return str(path), path.stem
    logging.warning(
        "Wake-word model %s not found -- falling back to bundled pretrained model %r. "
        "Train the real model (see README's local wake-word section) and drop it at this "
        "path to switch over with no other changes.",
        path, fallback_name,
    )
    return fallback_name, fallback_name
