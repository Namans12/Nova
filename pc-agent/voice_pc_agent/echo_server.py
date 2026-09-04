"""NOVA's proactive-speech MCP server (task #10): wraps `aioamazondevices`
so NOVA can Speak/Announce through the owner's real Echo devices directly --
no AWS Lambda, no Smart Home skill, no Login-with-Amazon OAuth client, no
manually-created Alexa Routine. The tradeoff for that lighter setup: it logs
in as the owner's own Amazon account (via a one-time interactive OTP flow,
never touching the password again afterward -- see register_echo.py, which
you run yourself) rather than using an official skill surface.

This module NEVER sees a real password. It only ever reads the session
tokens register_echo.py already produced (LOGIN_DATA_PATH) and re-uses them
via login_mode_stored_data(), which -- confirmed by reading
aioamazondevices' own source -- never touches login_password at all. If that
file doesn't exist yet, every tool here returns a clear "not registered"
error instead of crashing the gate's startup.

Run: python -m voice_pc_agent.echo_server (stdio transport, spawned by
gate/server.py exactly like every other upstream).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from aiohttp import ClientSession
from aioamazondevices.api import AmazonEchoApi
from aioamazondevices.const.metadata import SEQUENCE_BATCH_DELAY
from aioamazondevices.exceptions import CannotAuthenticate
from fastmcp import FastMCP

# call_alexa_speak()/call_alexa_announcement() don't actually send anything --
# they enqueue onto AmazonSequenceHandler's internal buffer and return
# immediately; the real HTTP POST fires SEQUENCE_BATCH_DELAY later from a
# detached asyncio.create_task() with no flush/await hook exposed anywhere in
# the library (confirmed by reading sequence.py's _enqueue_sequence/
# _process_batch directly -- there is no close()/flush() method to wait on).
# Found the hard way: a first live test returned {"spoken": True} with no
# error and no audio at all, because the calling process (a short-lived MCP
# stdio subprocess) tore down before that delayed task ever got to run. A
# fixed margin here, safely longer than the library's own 0.3s delay, is
# what actually lets the enqueued POST complete before this tool returns.
_SPEAK_FLUSH_MARGIN_SEC = SEQUENCE_BATCH_DELAY + 1.0

LOGIN_DATA_PATH = Path(
    os.environ.get("ECHO_LOGIN_DATA_PATH", str(Path(__file__).resolve().parents[1] / "echo-login-data.json"))
)
# Which device to target when the caller doesn't name one. Empty means "the
# first device found" -- fine for a single-Echo household, override via env
# for anyone with more than one.
DEFAULT_DEVICE_NAME = os.environ.get("ECHO_DEVICE_NAME", "").strip()

mcp = FastMCP("echo")

_session: ClientSession | None = None
_api: AmazonEchoApi | None = None
# Device metadata is stable for normal command traffic. Refreshing it on
# every speak/announce forced aioamazondevices to perform several Amazon API
# calls (and, in practice, sometimes its retry backoff) before every answer.
# Keep the selected device object warm and invalidate it only when the session
# has to be re-authenticated.
_device_cache: dict[str, object] = {}


def _load_login_data() -> dict | None:
    if not LOGIN_DATA_PATH.exists():
        return None
    return json.loads(LOGIN_DATA_PATH.read_text())


async def _get_api() -> AmazonEchoApi:
    """Lazily build and authenticate the one shared API client. Reused
    across calls -- aioamazondevices' own session_request() already retries
    on 429/503, and login_mode_stored_data() refreshes the bearer token from
    the stored refresh_token on demand, so there's no need to re-login on
    every single tool call."""
    global _session, _api
    if _api is not None:
        return _api
    login_data = _load_login_data()
    if login_data is None:
        raise RuntimeError(
            f"Echo is not registered yet. Run `python register_echo.py` from the pc-agent "
            f"directory once, interactively, to create {LOGIN_DATA_PATH.name}."
        )
    _session = ClientSession()
    # Neither login_email nor login_password is read by
    # login_mode_stored_data() -- confirmed in aioamazondevices' own source,
    # which authenticates purely from login_data's refresh_token -- so
    # placeholders are correct here, not a corner cut.
    _api = AmazonEchoApi(
        client_session=_session, login_email="unused-not-read-by-stored-data-login",
        login_password="unused-not-read-by-stored-data-login", login_data=login_data,
    )
    await _api.login.login_mode_stored_data()
    return _api


async def _pick_device(api: AmazonEchoApi, device_name: str | None):
    target_name = (device_name or DEFAULT_DEVICE_NAME).strip().lower()
    if target_name in _device_cache:
        return _device_cache[target_name]
    devices = await api.get_devices_data()
    if not devices:
        raise RuntimeError("No Echo devices found on this account.")
    if not target_name:
        device = next(iter(devices.values()))
        _device_cache[target_name] = device
        return device
    for device in devices.values():
        if device.account_name.strip().lower() == target_name:
            _device_cache[target_name] = device
            return device
    available = ", ".join(sorted(d.account_name for d in devices.values()))
    raise RuntimeError(f"No Echo device named {device_name!r}. Available: {available}")


async def _with_reauth_retry(coro_factory):
    """One retry via login_mode_stored_data() -- which re-derives a fresh
    bearer token from the stored refresh_token, never the password -- if the
    stored session has gone stale. Never retries a second time; a genuinely
    dead refresh token means re-running register_echo.py, not a loop here."""
    api = await _get_api()
    try:
        return await coro_factory(api)
    except CannotAuthenticate:
        _device_cache.clear()
        await api.login.login_mode_stored_data()
        return await coro_factory(api)


@mcp.tool
async def list_devices() -> dict:
    """List the Echo devices registered on this Amazon account."""
    api = await _get_api()
    devices = await api.get_devices_data()
    return {
        "devices": [
            {"name": d.account_name, "family": d.device_family, "serial": d.serial_number, "online": d.online}
            for d in devices.values()
        ]
    }


async def warm_cache(device_name: str | None = None) -> None:
    """Pre-populate the device cache once at startup, before any real
    request can arrive.

    Found live: the very first speak() in a fresh process pays the full
    get_devices_data() cost this module's own _device_cache comment already
    describes -- confirmed at ~22.5s in a real run (Amazon's communications-
    preferences refresh, with its own retry backoff, for every device on
    the account, not just the target one). That is longer than Alexa's own
    reprompt-listening window, so the owner's very next spoken instruction
    can arrive before NOVA's first answer is even heard, and Alexa silently
    stops listening in the meantime. Paying this cost once during startup,
    when nobody is mid-conversation, means every real answer for the rest
    of this process's life is fast instead of just the first one.

    A silent no-op if Echo isn't registered yet or the account can't be
    reached right now -- consistent with every other tool in this module;
    a real speak() call will surface and retry the actual error later.
    """
    if not LOGIN_DATA_PATH.exists():
        return
    try:
        api = await _get_api()
        await _pick_device(api, device_name)
    except Exception:
        logging.warning("Echo device cache warm-up failed; the first real speak() will retry", exc_info=True)


@mcp.tool
async def speak(text: str, device_name: str | None = None) -> dict:
    """Make a specific Echo device speak `text` right now. Leaving
    device_name unset targets the default device (ECHO_DEVICE_NAME, or the
    first device found if that's not set either)."""
    async def _do(api: AmazonEchoApi) -> None:
        device = await _pick_device(api, device_name)
        await api.call_alexa_speak(device, text)
        await asyncio.sleep(_SPEAK_FLUSH_MARGIN_SEC)
        return device.account_name

    spoken_on = await _with_reauth_retry(_do)
    return {"spoken": True, "device": spoken_on}


@mcp.tool
async def announce(text: str, device_name: str | None = None) -> dict:
    """Broadcast `text` as an Alexa announcement (the door-chime-then-speak
    style, audible to the whole multi-room group if the target device is
    part of one) rather than a plain Speak. Same device targeting as
    speak()."""
    async def _do(api: AmazonEchoApi) -> None:
        device = await _pick_device(api, device_name)
        await api.call_alexa_announcement(device, text)
        await asyncio.sleep(_SPEAK_FLUSH_MARGIN_SEC)
        return device.account_name

    announced_on = await _with_reauth_retry(_do)
    return {"announced": True, "device": announced_on}


if __name__ == "__main__":
    mcp.run()
