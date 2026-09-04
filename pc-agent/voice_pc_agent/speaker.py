from __future__ import annotations

import asyncio
import functools
import logging
import subprocess
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from uuid import uuid4

import edge_tts
import pychromecast

# Found live in a real production log: the device sat on this exact app id
# ("Default Media Receiver") between responses, and _cast_once() quit and
# immediately relaunched THE SAME app on every single utterance, costing
# ~2s of pure waste per response. Only a *different* app (e.g. Bluetooth
# Audio, Spotify Connect) actually needs quitting -- see _cast_once().
_DEFAULT_MEDIA_RECEIVER = pychromecast.APP_MEDIA_RECEIVER  # "CC1AD845"

# Edge TTS circuit breaker. Found live: Microsoft's endpoint 403'd on every
# single request across a whole session, so every response paid ~2s failing
# before falling back to SAPI, and dumped a full traceback into the log each
# time. Probing it once per cooldown instead of once per utterance keeps the
# nicer voice available if/when it starts working again, without paying for
# it on every response while it's down.
_EDGE_FAILURES_BEFORE_COOLDOWN = 2
_EDGE_COOLDOWN_SEC = 600.0


def _audio_duration(path: Path) -> float:
    """Best-effort clip length in seconds, used only when the Cast receiver
    doesn't report one. Exact for the SAPI .wav path (a real header read);
    for .mp3 there's no cheap exact answer, so it returns 0.0 rather than
    guessing -- callers treat 0.0 as "unknown", never as "instant"."""
    if path.suffix.lower() != ".wav":
        return 0.0
    try:
        import wave

        with wave.open(str(path), "rb") as handle:
            frames = handle.getnframes()
            rate = handle.getframerate()
            return frames / rate if rate else 0.0
    except Exception:
        logging.debug("Could not read duration from %s", path, exc_info=True)
        return 0.0


class MiniSpeaker:
    """Generate a short MP3 and make the Home Mini fetch it over the LAN."""

    def __init__(self, name: str, lan_ip: str, port: int) -> None:
        self.name = name
        self.lan_ip = lan_ip
        self.port = port
        self.cache_dir = Path("media-cache").resolve()
        self.cache_dir.mkdir(exist_ok=True)
        self._server: ThreadingHTTPServer | None = None
        # A connected Chromecast plus the browser whose zeroconf instance
        # keeps it resolvable -- both deliberately kept alive across say()
        # calls rather than rediscovered per response (that cost 5.4s every
        # single time, measured from a real log).
        # Named _device, NOT _cast: _cast is the method below, and an
        # attribute of the same name silently shadows it (caught live --
        # "TypeError: 'NoneType' object is not callable" on the first real
        # say() after this rewrite).
        self._device: pychromecast.Chromecast | None = None
        self._browser = None
        # say() runs its cast work in a worker thread, and dispatches are now
        # concurrent tasks (wakeword.py), so two responses really can reach
        # the cast path at once. Serialize them: one shared, stateful device
        # connection is not safe to drive from two threads simultaneously.
        self._cast_lock = Lock()
        self._edge_failures = 0
        self._edge_retry_at = 0.0
        self._last_duration = 0.0

    def start(self) -> None:
        if not self.name:
            logging.warning("GOOGLE_HOME_NAME is empty; spoken responses will be logged only")
            return
        if not self.lan_ip:
            raise ValueError("LAN_IP is required when GOOGLE_HOME_NAME is configured")
        handler = functools.partial(SimpleHTTPRequestHandler, directory=str(self.cache_dir))
        self._server = ThreadingHTTPServer(("0.0.0.0", self.port), handler)
        Thread(target=self._server.serve_forever, name="home-mini-media", daemon=True).start()

    def stop(self) -> None:
        """Tear down the persistent cast connection and its discovery browser.
        Only meaningful because they're now deliberately long-lived; the
        previous per-call discover/connect/teardown cycle had nothing to
        clean up between responses."""
        with self._cast_lock:
            self._drop_cast()
        if self._server is not None:
            self._server.shutdown()
            self._server = None

    async def say(self, text: str) -> float:
        """Speak `text`, returning roughly how many seconds of audio it is.

        Returns as soon as playback STARTS, not when it finishes -- so the
        duration is what lets a caller know how long NOVA will still be
        talking. The local wake-word pipeline needs exactly that: its
        follow-up listening window would otherwise open while the speaker is
        still mid-sentence and hear NOVA's own voice as the user's next
        command. 0.0 means "unknown/nothing spoken", not "instant".
        """
        if not self.name:
            logging.info("Voice response: %s", text)
            return 0.0
        filename, content_type = await self._synthesize(text)
        media_url = f"http://{self.lan_ip}:{self.port}/{filename}"
        await asyncio.to_thread(self._cast, media_url, content_type)
        if self._last_duration > 0:
            return self._last_duration
        return _audio_duration(self.cache_dir / filename)

    async def _synthesize(self, text: str) -> tuple[str, str]:
        if time.monotonic() >= self._edge_retry_at:
            filename = f"{uuid4().hex}.mp3"
            output = self.cache_dir / filename
            try:
                await asyncio.wait_for(
                    edge_tts.Communicate(text, voice="en-US-AvaMultilingualNeural").save(str(output)),
                    timeout=6.0,
                )
                if not (output.exists() and output.stat().st_size > 0):
                    raise RuntimeError("Edge TTS produced an empty or missing file")
                self._edge_failures = 0
                return filename, "audio/mpeg"
            except Exception as exc:
                self._edge_failures += 1
                # Deliberately not exc_info=True: this fails in a predictable,
                # already-understood way (a 403 from Microsoft's endpoint) and
                # the full traceback buried everything else in the real log.
                logging.warning(
                    "Edge TTS failed (%d consecutive): %s -- using offline Windows speech",
                    self._edge_failures, exc,
                )
                if self._edge_failures >= _EDGE_FAILURES_BEFORE_COOLDOWN:
                    self._edge_retry_at = time.monotonic() + _EDGE_COOLDOWN_SEC
                    logging.warning(
                        "Skipping Edge TTS for %.0f minutes; SAPI is primary until then",
                        _EDGE_COOLDOWN_SEC / 60,
                    )
        filename = f"{uuid4().hex}.wav"
        await asyncio.to_thread(self._sapi_synthesize, text, self.cache_dir / filename)
        return filename, "audio/wav"

    @staticmethod
    def _sapi_synthesize(text: str, output: Path) -> None:
        script = Path(__file__).resolve().parents[1] / "sapi_tts.ps1"
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "-Text",
                text,
                "-OutputPath",
                str(output),
            ],
            check=False,
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0 or not output.exists():
            raise RuntimeError("Windows speech synthesis failed")

    def _cast(self, media_url: str, content_type: str) -> None:
        # Found live: identical code against the identical device produced
        # real, audible playback on one run and genuine silence (status
        # stuck at UNKNOWN, never reached playing, confirmed not heard) on
        # another -- real Cast-protocol/device-side flakiness, not a logic
        # bug fixable by tuning polling further. A fresh, complete retry
        # (new discovery, new connection, new quit+launch+load) is the
        # standard, appropriate response to this class of transient
        # hiccup -- most real-world pychromecast usage hits this sooner or
        # later and this is how it's normally handled.
        with self._cast_lock:
            last_error: Exception | None = None
            for attempt in range(1, 3):
                try:
                    self._cast_once(media_url, content_type)
                    return
                except Exception as exc:
                    last_error = exc
                    logging.warning("Cast attempt %d/2 failed: %s", attempt, exc)
                    # Whatever went wrong, the cached connection is now
                    # suspect -- drop it so the retry does a genuinely fresh
                    # discover+connect rather than reusing the thing that
                    # just failed. This is what keeps the persistent
                    # connection from turning a transient hiccup into a
                    # permanently broken speaker.
                    self._drop_cast()
                    if attempt < 2:
                        time.sleep(2)
            raise last_error  # type: ignore[misc]

    def _connected_cast(self) -> pychromecast.Chromecast:
        """Return a live connection, reusing the existing one when possible.

        Rediscovering per response cost 5.4s every single time (measured
        from a real production log) -- for a fast-path command whose actual
        work takes milliseconds, that discovery WAS the response time.
        """
        cached = self._device
        if cached is not None and cached.socket_client.is_connected:
            return cached
        if cached is not None:
            logging.info("Cached cast connection went stale; rediscovering")
            self._drop_cast()
        # get_chromecasts()'s own defaults are the real hang risk here, not
        # anything downstream: discover_chromecasts() (the mDNS scan) is
        # bounded to 5s by pychromecast's own default, but the per-device
        # CONNECT step that follows defaults to tries=None (infinite
        # retries) and timeout=None (30s per attempt) -- found live, after
        # a real spoken response silently never arrived and the process
        # just sat there with no error at all. Bounding both explicitly
        # here is what actually prevents an unreachable/slow-to-respond
        # device from hanging this call forever; there is no asyncio-level
        # timeout that can safely substitute for this (asyncio.wait_for
        # around asyncio.to_thread doesn't stop the underlying blocking
        # call, it only stops waiting for it -- confirmed the hard way
        # elsewhere in this project, see wakeword.py).
        chromecasts, browser = pychromecast.get_chromecasts(tries=2, retry_wait=1, timeout=5)
        # .device.friendly_name doesn't exist on the installed pychromecast
        # version -- Chromecast now exposes the friendly name directly via
        # .name (confirmed by reading the real installed source).
        cast = next((item for item in chromecasts if item.name == self.name), None)
        if cast is None:
            browser.stop_discovery()
            raise RuntimeError(f"Google Home device {self.name!r} was not found")
        cast.wait(timeout=10)
        # The browser is kept alive alongside the cast, NOT stopped here:
        # its zeroconf instance is what lets the socket client re-resolve
        # the device if its address changes, which is precisely the point
        # of holding the connection open across responses. stop() tears
        # both down together.
        self._device = cast
        self._browser = browser
        return cast

    def _drop_cast(self) -> None:
        if self._device is not None:
            try:
                # The old per-call code stopped the discovery browser but
                # never disconnected the Chromecast itself, leaking one live
                # TCP connection to the device per response -- confirmed on
                # the running agent, which held three sockets to port 8009
                # after exactly three spoken responses.
                self._device.disconnect(timeout=5)
            except Exception:
                logging.debug("Ignoring error while disconnecting cast", exc_info=True)
            self._device = None
        if self._browser is not None:
            try:
                self._browser.stop_discovery()
            except Exception:
                logging.debug("Ignoring error while stopping cast discovery", exc_info=True)
            self._browser = None

    def _cast_once(self, media_url: str, content_type: str) -> None:
        self._last_duration = 0.0
        cast = self._connected_cast()
        # Found live: the device can already have a DIFFERENT app/media
        # session active (Spotify Connect, Bluetooth Audio, etc.) from
        # something unrelated cast to it earlier -- calling play() on an
        # ambiguous session resumed THAT instead of our own clip (confirmed:
        # the owner heard a song playing, not the TTS text). Quitting that
        # removes the ambiguity.
        #
        # But quitting the DEFAULT MEDIA RECEIVER -- which is what our own
        # previous response leaves running -- just forces a pointless
        # teardown/relaunch of the exact same app. A real log showed
        # "Stopping current app 'CC1AD845'" followed immediately by
        # "Launching app CC1AD845" on every single response, ~2s of pure
        # waste. play_media() replaces the loaded media on an already-running
        # receiver perfectly well, so leave it be.
        app_id = cast.status.app_id if cast.status is not None else None
        if app_id is not None and app_id != _DEFAULT_MEDIA_RECEIVER:
            logging.info(
                "Cast is running a different app (app_id=%s display_name=%s) -- quitting it first",
                app_id, cast.status.display_name,
            )
            cast.quit_app(timeout=10)

        # A short, finite MP3/WAV clip is BUFFERED media, not LIVE -- this
        # was passing no explicit stream_type at all, which defaults to
        # "LIVE" (pychromecast's own default), semantically wrong for a
        # one-shot clip with a real end.
        cast.media_controller.play_media(media_url, content_type, stream_type="BUFFERED")
        # play_media() only confirms the device ACCEPTED the load command,
        # not that it actually fetched the file and started audio --
        # confirmed live: a prior call returned with no error at all and
        # nothing was ever heard. block_until_active() plus checking real
        # player state is what actually tells us whether playback happened,
        # instead of trusting silence as success.
        cast.media_controller.block_until_active(timeout=10)
        status = cast.media_controller.status
        # A single check right after block_until_active() isn't enough
        # margin -- confirmed live twice: after a quit forced the Default
        # Media Receiver to relaunch, real runs reported IDLE (then later
        # UNKNOWN) and this code raised, but the clip audibly played moments
        # later anyway both times. UNKNOWN/BUFFERING are real, valid
        # transient states while a load is still in flight -- only
        # PLAYING/PAUSED mean the load actually finished, so this keeps
        # polling through every other state instead of exiting the moment it
        # merely leaves IDLE. Polled at 0.5s rather than the original 2s:
        # same ~12s ceiling for a genuinely stuck load, but the common case
        # (ready on the very next poll) no longer costs a flat 2s of silence
        # after the audio is already playing.
        for _ in range(24):
            if status.player_is_playing or status.player_is_paused:
                break
            time.sleep(0.5)
            cast.media_controller.update_status()
            status = cast.media_controller.status
        logging.info(
            "Cast status after play_media: player_state=%s idle=%s playing=%s paused=%s",
            getattr(status, "player_state", None), status.player_is_idle,
            status.player_is_playing, status.player_is_paused,
        )
        if status.player_is_idle:
            raise RuntimeError(
                f"Cast device {self.name!r} never loaded the media -- "
                f"it may not have been able to fetch {media_url}"
            )
        if status.player_is_paused:
            # Found live: media loads correctly but the receiver leaves it
            # PAUSED instead of honoring autoplay=True -- a known real quirk
            # on some Cast receivers (Home Mini/Nest Mini in particular), not
            # something autoplay=True alone fixes. play() explicitly resumes.
            logging.info("Cast loaded but stayed paused -- sending an explicit play() to resume it")
            cast.media_controller.play()
            cast.media_controller.update_status()
            status = cast.media_controller.status
            logging.info(
                "Cast status after explicit play(): player_state=%s playing=%s",
                getattr(status, "player_state", None), status.player_is_playing,
            )
        if not status.player_is_playing:
            raise RuntimeError(
                f"Cast device {self.name!r} loaded {media_url} but never reached the "
                f"playing state (last state: {getattr(status, 'player_state', None)!r})"
            )
        # The receiver reports the real decoded duration once the media is
        # loaded -- more trustworthy than anything derived locally, since it
        # reflects what the device will actually play. Falls back to reading
        # the file directly (see _audio_duration) when it isn't populated.
        self._last_duration = float(getattr(status, "duration", None) or 0.0)
