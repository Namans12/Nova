from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import websockets

from .approvals import ApprovalManager
from .audit import AuditLog
from .command_recipes import CommandRecipeStore
from .config import Settings
from .dispatcher import DispatchResult, Dispatcher
from . import echo_server
from .gate import _connect_persistent_upstream_client, build_gate
from .local_voice import EchoVoice, LocalVoice
from .policy import PolicyEngine
from .speaker import MiniSpeaker
from .triggers import TriggerScheduler, TriggerStore, fire_trigger
from .wakeword import LocalWakeWordPipeline, resolve_wakeword_model


class _SuppressCosmeticNotificationWarnings(logging.Filter):
    """Purely cosmetic console noise, filtered for readability only --
    confirmed by reading the actual source, not assumed.

    Every "Failed to validate notification: ..." line comes from ONE place:
    mcp/shared/session.py's own _receive_loop(), which wraps notification
    handling in a broad try/except specifically so a single bad/unexpected
    notification from an upstream MCP server can never crash the whole
    session -- it logs a warning and keeps going. This only ever fires
    while forwarding an upstream's own log/debug chatter (desktop-commander,
    searxng, etc. announcing their own startup); it is never on the path a
    real tool CALL or its response takes, so silencing it cannot hide a
    real dispatch/tool failure.

    The specific case seen live: connecting the gate's persistent upstream
    client (gate/server.py's _connect_persistent_upstream_client, added
    when a raw per-request reconnect was measured at ~55s -- see logs.md)
    happens once at boot, before any real request context exists yet for
    FastMCP's get_context() to forward an upstream's startup notification
    into -- so it correctly raises "No active context found.", caught by
    the same try/except. Under the OLD per-request-reconnect code this
    exact warning repeated on every single command instead of once at boot
    -- filtering it here is strictly quieter than before, not a new gap.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith("Failed to validate notification:")


async def _handle_message(
    raw: str, dispatcher: Dispatcher, approvals: ApprovalManager, speaker, socket,
    trigger_store: TriggerStore | None = None, trigger_speaker=None, echo_device_name: str | None = None,
) -> None:
    """`speaker` is whichever voice owns THIS channel -- for the relay that's
    an EchoVoice, so an Alexa-originated request is answered by the same
    Echo that heard it rather than by a different device in another room.
    Any object with MiniSpeaker's `async say(text) -> float` works here; see
    local_voice.py.

    `trigger_speaker` is deliberately separate: a webhook trigger arrives on
    this same socket, but nobody spoke to an Echo to cause it -- it came
    from a phone POST -- so its answer belongs on the PC, not read aloud
    into whatever room the Echo happens to be in. Falls back to `speaker`
    when not supplied."""
    try:
        payload = json.loads(raw)
        message_type = payload["type"]
    except (KeyError, ValueError, json.JSONDecodeError):
        logging.warning("Ignored malformed relay message")
        return

    if message_type == "approval_decision":
        request_id = payload.get("id")
        approved = payload.get("approved")
        if not isinstance(request_id, str) or not isinstance(approved, bool):
            logging.warning("Ignored malformed approval_decision message")
            return
        approvals.resolve(request_id, approved)
        return

    if message_type == "webhook_trigger":
        # Phase 3 (event triggers): the Worker's /trigger route already
        # checked the SHARED TRIGGER_TOKEN before relaying this at all --
        # it has no way to check anything more specific, since individual
        # trigger definitions and their own per-trigger tokens live only in
        # this process's local triggers.sqlite (TriggerStore), never sent to
        # or stored by the Worker. This is the actual security decision:
        # does THIS named trigger exist, is it enabled, and does its own
        # token match.
        name = payload.get("name")
        token = payload.get("token")
        if not isinstance(name, str) or not isinstance(token, str):
            logging.warning("Ignored malformed webhook_trigger message")
            return
        if trigger_store is None:
            logging.warning("Received a webhook_trigger but ENABLE_TRIGGERS is not set -- ignoring")
            return
        trigger = await trigger_store.verify_webhook(name, token)
        if trigger is None:
            logging.warning("Rejected webhook_trigger for %r -- unknown trigger, disabled, or bad token", name)
            return
        logging.info("Webhook trigger %r fired", name)
        await fire_trigger(
            dispatcher, trigger_speaker if trigger_speaker is not None else speaker, trigger,
            approvals=approvals, echo_device_name=echo_device_name,
        )
        return

    if message_type != "command":
        logging.warning("Ignored relay message of unknown type=%r", message_type)
        return

    utterance = payload.get("utterance")
    history = payload.get("history")
    if not isinstance(utterance, str):
        logging.warning("Ignored malformed relay command")
        return
    command_id = payload.get("id")
    requested_at = payload.get("requestedAt")
    received_at = time.perf_counter()
    relay_ms = None
    if isinstance(requested_at, str):
        try:
            requested_dt = datetime.fromisoformat(requested_at.replace("Z", "+00:00"))
            relay_ms = (datetime.now(timezone.utc) - requested_dt.astimezone(timezone.utc)).total_seconds() * 1000
        except ValueError:
            pass
    logging.info(
        "Received voice command id=%s relay_ms=%s",
        command_id or "(unknown)",
        f"{relay_ms:.1f}" if relay_ms is not None else "unknown",
    )
    location = payload.get("location")
    if not isinstance(location, dict):
        location = None
    elif not (
        isinstance(location.get("countryCode"), str)
        and isinstance(location.get("postalCode"), str)
    ):
        location = None
    try:
        dispatch_started = time.perf_counter()
        if location:
            result = await dispatcher.handle(
                utterance,
                history=history if isinstance(history, list) else None,
                location=location,
            )
        else:
            # Preserve the pre-location call shape for local callers and
            # older test doubles that only accept utterance/history.
            result = await dispatcher.handle(
                utterance,
                history=history if isinstance(history, list) else None,
            )
        dispatch_ms = (time.perf_counter() - dispatch_started) * 1000
        speech_started = time.perf_counter()
        await speaker.say(result.spoken)
        speech_ms = (time.perf_counter() - speech_started) * 1000
        total_ms = (time.perf_counter() - received_at) * 1000
        logging.info(
            "Completed voice action id=%s category=%s dispatch_ms=%.1f speech_ms=%.1f total_ms=%.1f",
            command_id or "(unknown)", result.category, dispatch_ms, speech_ms, total_ms,
        )
    except Exception:
        logging.exception("Voice command failed")
        result = DispatchResult("That command could not be completed.", "error")
        await speaker.say(result.spoken)

    # Task #5: report the result back so the Worker's DO can persist it as
    # this turn's other half (worker/src/index.ts's `turns` table) -- the
    # PC agent itself never remembers anything across a restart/reconnect,
    # the DO does. Best-effort: if the socket is already gone, the next
    # command's history just has one less turn in it, not a crash.
    try:
        await socket.send(json.dumps({
            "type": "result", "utterance": utterance, "spoken": result.spoken, "category": result.category,
        }))
    except Exception:
        logging.warning("Could not report result back to the relay; history for this turn will be missing")


async def run() -> None:
    settings = Settings.from_environment()
    policy = PolicyEngine()
    audit = AuditLog(settings.audit_db_path)
    recipe_store = CommandRecipeStore(settings.recipe_db_path) if settings.enable_command_recipes else None
    approvals = ApprovalManager(
        ntfy_base_url=settings.ntfy_base_url,
        ntfy_topic=settings.ntfy_topic,
        approval_token=settings.approval_token,
        worker_approve_url=settings.worker_approve_url,
        timeout_sec=settings.approval_timeout_sec,
    )
    dispatcher = Dispatcher(
        settings.workspace, settings.enable_pi_agent,
        policy=policy, audit=audit, approvals=approvals,
        enable_gate=settings.enable_gate, approval_timeout_sec=settings.approval_timeout_sec,
        pi_provider=settings.pi_provider, pi_model=settings.pi_model,
        enable_local_model=settings.enable_local_model,
        local_model_provider=settings.local_model_provider,
        local_model=settings.local_model,
        enable_codex_echo_tools=settings.enable_codex_echo_tools,
        recipe_store=recipe_store,
    )
    # One answer device per channel. The PC-side channels (wake word,
    # triggers) answer on this machine; the Alexa channel answers on the
    # Echo that heard the request. Previously EVERY channel spoke through
    # the Cast device while other paths independently spoke on the Echo,
    # which is what put the same answer on two devices at once.
    if settings.enable_cast_speaker:
        local_speaker = MiniSpeaker(settings.google_home_name, settings.lan_ip, settings.media_port)
        logging.info("ENABLE_CAST_SPEAKER is set; PC-side answers go to the Cast device, not this PC")
    else:
        local_speaker = LocalVoice()
    local_speaker.start()
    echo_speaker = EchoVoice(settings.echo_device_name)
    echo_speaker.start()
    # Pay Echo's ~20s device-cache cold-start cost now, during startup,
    # rather than during the owner's first real conversation -- see
    # echo_server.warm_cache's docstring for the measured failure this
    # caused (a slow first answer outlasting Alexa's own reprompt window).
    await echo_server.warm_cache(settings.echo_device_name)
    if not approvals.configured:
        logging.warning("NTFY_TOPIC is not set; tier-1 actions will be denied until approvals are configured")

    gate_task: asyncio.Task | None = None
    upstream_client = None
    if settings.enable_gate:
        # Real device control (task #11), memory (task #5), and web search
        # (task #6). Connecting once here and holding it open for the gate's
        # whole lifetime is the fix for a real, measured bug: passing a raw
        # config dict to create_proxy() (the old code) meant EVERY incoming
        # Pi invocation paid a fresh ~55s cost reconnecting to all six
        # upstreams, since Pi runs --no-session and is a fresh subprocess
        # every time -- confirmed with three back-to-back timed connections
        # against the real running gate, all ~55s, no warm-up benefit. See
        # gate/server.py's _connect_persistent_upstream_client docstring.
        upstream_client = await _connect_persistent_upstream_client(searxng_url=settings.searxng_url)
        gate = build_gate(policy=policy, audit=audit, approvals=approvals, upstream_client=upstream_client)
        gate_task = asyncio.create_task(
            gate.run_async(transport="http", host=settings.gate_host, port=settings.gate_port, show_banner=False)
        )
        logging.info("Gate listening on http://%s:%s/mcp", settings.gate_host, settings.gate_port)
    else:
        logging.info("ENABLE_GATE is not set; real device control (task #11) is off, Codex stays read-only")

    wakeword_task: asyncio.Task | None = None
    pipeline: LocalWakeWordPipeline | None = None
    if settings.enable_local_wake_word:
        # Task #17: opens a real microphone the moment it starts. Feeds
        # straight into the same Dispatcher every Alexa command already
        # goes through -- see wakeword.py's own module docstring for why
        # that's deliberate, not a shortcut.
        model_path, wakeword_name = resolve_wakeword_model(settings.wakeword_model_path, settings.wakeword_fallback_name)
        pipeline = LocalWakeWordPipeline(
            dispatcher, local_speaker,
            wakeword_model_path=model_path, wakeword_name=wakeword_name, threshold=settings.wakeword_threshold,
            whisper_model=settings.whisper_model, whisper_device=settings.whisper_device,
            whisper_compute_type=settings.whisper_compute_type,
            approvals=approvals, echo_device_name=settings.echo_device_name,
        )
        wakeword_task = asyncio.create_task(pipeline.run())
    else:
        logging.info("Local mic wake-word channel is disabled; Echo commands remain enabled")

    trigger_scheduler_task: asyncio.Task | None = None
    trigger_store: TriggerStore | None = None
    if settings.enable_triggers:
        # Phase 3: timed (schedule) and event (webhook) triggers that reach
        # the exact same Dispatcher.handle() every voice command already
        # goes through. Schedule triggers are polled by TriggerScheduler
        # (this background task); webhook triggers fire from
        # _handle_message() above, reached via the Worker's own /trigger
        # route -- see triggers.py's module docstring.
        trigger_store = TriggerStore(settings.triggers_db_path)
        trigger_scheduler_task = asyncio.create_task(
            TriggerScheduler(
                trigger_store, dispatcher, local_speaker, poll_interval_sec=settings.trigger_poll_interval_sec,
                approvals=approvals, echo_device_name=settings.echo_device_name,
            ).run()
        )
    else:
        logging.info("ENABLE_TRIGGERS is not set; scheduled/webhook triggers (Phase 3) are off")

    try:
        backoff = 1
        while True:
            try:
                async with websockets.connect(
                    settings.worker_ws_url,
                    additional_headers={"Authorization": f"Bearer {settings.pc_token}"},
                    # `websockets` 15+ auto-detects proxy environment and
                    # Windows proxy settings.  NOVA connects directly to its
                    # own public Cloudflare Worker; forcing the direct path
                    # avoids a blocked corporate/system proxy producing
                    # WinError 5 before the authenticated handshake occurs.
                    proxy=None,
                    ping_interval=20,
                    ping_timeout=20,
                ) as socket:
                    logging.info("Connected to command relay")
                    backoff = 1
                    async for raw in socket:
                        # echo_speaker, not local_speaker: this is the Alexa
                        # channel, so the answer belongs on the Echo that
                        # heard the request.
                        await _handle_message(
                            raw, dispatcher, approvals, echo_speaker, socket, trigger_store,
                            trigger_speaker=local_speaker, echo_device_name=settings.echo_device_name,
                        )
            except Exception:
                logging.exception("Relay connection failed; retrying in %s seconds", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
    finally:
        if gate_task is not None:
            gate_task.cancel()
            try:
                await gate_task
            except (asyncio.CancelledError, Exception):
                pass
        if upstream_client is not None:
            try:
                await upstream_client.__aexit__(None, None, None)
            except Exception:
                logging.warning("Error disconnecting the persistent upstream client", exc_info=True)
        if wakeword_task is not None:
            wakeword_task.cancel()
            try:
                await wakeword_task
            except (asyncio.CancelledError, Exception):
                pass
        # run()'s own task is the mic-listening loop; a command it's still
        # actively handling (transcribing, waiting on Codex/approval,
        # speaking) runs as a separate spawned task (see wakeword.py's
        # _run_dispatch) so a slow dispatch never blocks new wake-word
        # detection. Cancelling wakeword_task above does NOT cancel that
        # separate task -- it would otherwise be orphaned, still running
        # after everything else has shut down.
        if pipeline is not None and pipeline._active_task is not None and not pipeline._active_task.done():
            pipeline._active_task.cancel()
            try:
                await pipeline._active_task
            except (asyncio.CancelledError, Exception):
                pass
        if trigger_scheduler_task is not None:
            trigger_scheduler_task.cancel()
            try:
                await trigger_scheduler_task
            except (asyncio.CancelledError, Exception):
                pass
        # MiniSpeaker (only wired when ENABLE_CAST_SPEAKER is on) holds a
        # long-lived Cast connection and a zeroconf discovery browser open
        # across responses -- real background threads needing an explicit
        # teardown. LocalVoice/EchoVoice have nothing to tear down and
        # implement stop() as a no-op purely so this stays uniform.
        local_speaker.stop()
        echo_speaker.stop()


if __name__ == "__main__":
    # The scheduled task runs directly under pythonw.exe so no console can
    # flash. Keep the same durable diagnostics that the old PowerShell/cmd
    # wrapper captured, including startup and relay-connect health markers.
    log_path = os.environ.get(
        "NOVA_LOG_PATH", str(Path(__file__).resolve().parents[1] / "agent-error.log")
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        filename=log_path,
        encoding="utf-8",
    )
    logging.getLogger().addFilter(_SuppressCosmeticNotificationWarnings())
    # This exact "reusing existing session" line is fastmcp's own warning
    # about the trade-off gate/server.py deliberately made on purpose (see
    # _connect_persistent_upstream_client's docstring) -- logging it once at
    # boot would be useful, but fastmcp logs it on every single tool call,
    # which is just restating a fixed, already-understood design choice
    # once per command. UpstreamSessionSerializer (gate/middleware.py) is
    # what actually guards the real risk that message is warning about.
    logging.getLogger("fastmcp.server.providers.proxy").setLevel(logging.WARNING)
    asyncio.run(run())
