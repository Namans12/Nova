"""Away-alerts: telling the owner something finished while they weren't there.

Deliberately separate from ANSWERS. The answer goes to exactly one device --
whichever channel the request came in on (local_voice.py). An away-alert is a
short heads-up that goes wherever the owner might actually be, which is by
definition somewhere else. Keeping them separate is what fixes the
same-answer-on-two-devices problem: previously triggers.py sent the full
answer text through here AND spoke it, so every trigger firing said the same
thing twice on two devices.

`send_away_alert` never includes the answer text, by construction -- it takes
a short summary line and nothing else. If you want the owner to hear the
answer, speak it; if you want them to know it's ready, alert them.
"""
from __future__ import annotations

import logging

from . import echo_server
from .approvals import ApprovalManager
from .audit import AuditLog


async def send_away_alert(
    audit: AuditLog,
    summary: str,
    *,
    approvals: ApprovalManager | None = None,
    echo_device_name: str | None = None,
    skip_echo: bool = False,
    action: str = "away_alert",
) -> None:
    """Phone push + a short Echo announcement. Best-effort on both legs --
    either can fail without affecting the other or the caller's turn.

    `skip_echo` exists for the one case where the Echo is already the
    answer device (an Alexa-originated request): announcing there too would
    put the same device through two utterances for one request, which is
    the exact thing this module exists to prevent.

    Calls echo_server in-process rather than as a gate tool call: this is
    NOVA's own orchestration deciding where to put its own notification,
    not a command taking an action, so there's no policy decision to make
    (echo_server's tools are Tier 0 for exactly this reason -- see
    policy.py's ECHO_TOOLS comment). Audited anyway, for observability.
    """
    row_id = await audit.record(
        utterance="(internal)", action=action, tier=0, decision="allow", reason="away alert",
    )
    delivered: list[str] = []

    if approvals is not None:
        try:
            if await approvals.notify(summary):
                delivered.append("phone")
        except Exception:
            logging.warning("Away-alert phone push failed", exc_info=True)

    if not skip_echo:
        try:
            await echo_server.announce(summary, echo_device_name or None)
            delivered.append("echo")
        except Exception:
            logging.warning("Away-alert Echo announcement failed", exc_info=True)

    await audit.resolve(row_id, ",".join(delivered) if delivered else "failed")


async def notify_via_echo(audit: AuditLog, message: str, *, action: str = "echo_announce") -> None:
    """Back-compat shim for the older single-destination helper. Prefer
    send_away_alert(), which also reaches the phone and knows when the Echo
    would be a duplicate."""
    await send_away_alert(audit, message, action=action)
