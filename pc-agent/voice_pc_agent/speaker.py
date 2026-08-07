from __future__ import annotations

import asyncio
import functools
import logging
import subprocess
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import edge_tts
import pychromecast


class MiniSpeaker:
    """Generate a short MP3 and make the Home Mini fetch it over the LAN."""

    def __init__(self, name: str, lan_ip: str, port: int) -> None:
        self.name = name
        self.lan_ip = lan_ip
        self.port = port
        self.cache_dir = Path("media-cache").resolve()
        self.cache_dir.mkdir(exist_ok=True)
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> None:
        if not self.name:
            logging.warning("GOOGLE_HOME_NAME is empty; spoken responses will be logged only")
            return
        if not self.lan_ip:
            raise ValueError("LAN_IP is required when GOOGLE_HOME_NAME is configured")
        handler = functools.partial(SimpleHTTPRequestHandler, directory=str(self.cache_dir))
        self._server = ThreadingHTTPServer(("0.0.0.0", self.port), handler)
        Thread(target=self._server.serve_forever, name="home-mini-media", daemon=True).start()

    async def say(self, text: str) -> None:
        if not self.name:
            logging.info("Voice response: %s", text)
            return
        filename = f"{uuid4().hex}.mp3"
        output = self.cache_dir / filename
        content_type = "audio/mpeg"
        try:
            await edge_tts.Communicate(text, voice="en-US-AvaMultilingualNeural").save(str(output))
        except Exception:
            logging.warning("Edge TTS failed; using offline Windows speech", exc_info=True)
            filename = f"{uuid4().hex}.wav"
            output = self.cache_dir / filename
            await asyncio.to_thread(self._sapi_synthesize, text, output)
            content_type = "audio/wav"
        media_url = f"http://{self.lan_ip}:{self.port}/{filename}"
        await asyncio.to_thread(self._cast, media_url, content_type)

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
        )
        if completed.returncode != 0 or not output.exists():
            raise RuntimeError("Windows speech synthesis failed")

    def _cast(self, media_url: str, content_type: str) -> None:
        chromecasts, browser = pychromecast.get_chromecasts()
        try:
            cast = next((item for item in chromecasts if item.device.friendly_name == self.name), None)
            if cast is None:
                raise RuntimeError(f"Google Home device {self.name!r} was not found")
            cast.wait(timeout=10)
            cast.media_controller.play_media(media_url, content_type)
        finally:
            browser.stop_discovery()
