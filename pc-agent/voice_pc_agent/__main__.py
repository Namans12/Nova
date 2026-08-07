from __future__ import annotations

import asyncio
import json
import logging

import websockets

from .config import Settings
from .dispatcher import Dispatcher
from .speaker import MiniSpeaker


async def run() -> None:
    settings = Settings.from_environment()
    dispatcher = Dispatcher(settings.workspace, settings.enable_pi_agent)
    speaker = MiniSpeaker(settings.google_home_name, settings.lan_ip, settings.media_port)
    speaker.start()
    backoff = 1
    while True:
        try:
            async with websockets.connect(
                settings.worker_ws_url,
                additional_headers={"Authorization": f"Bearer {settings.pc_token}"},
                ping_interval=20,
                ping_timeout=20,
            ) as socket:
                logging.info("Connected to command relay")
                backoff = 1
                async for raw in socket:
                    try:
                        payload = json.loads(raw)
                        utterance = payload["utterance"]
                        if not isinstance(utterance, str):
                            raise ValueError("utterance must be a string")
                        result = await dispatcher.handle(utterance)
                        logging.info("Completed voice action category=%s", result.category)
                        await speaker.say(result.spoken)
                    except (KeyError, ValueError, json.JSONDecodeError):
                        logging.warning("Ignored malformed relay command")
                    except Exception:
                        logging.exception("Voice command failed")
                        await speaker.say("That command could not be completed.")
        except Exception:
            logging.exception("Relay connection failed; retrying in %s seconds", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(run())
