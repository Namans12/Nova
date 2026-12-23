from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class ApprovalOutcome:
    approved: bool
    reason: str  # "approved" | "denied" | "timeout" | "not_configured" | "could_not_send" | deny_all()'s reason


class ApprovalManager:
    """Publishes a tier-1 approval request to ntfy (see spec.md section 6/7)
    and waits for the decision. The decision itself does not arrive via
    ntfy's subscribe API -- it arrives asynchronously over the same
    outbound WebSocket NOVA already holds to the Cloudflare Worker, once a
    human taps the notification's action button, which POSTs straight to
    the Worker's /approve endpoint, which relays it down that socket. See
    worker/src/index.ts and __main__.py's message-type dispatch.

    This class only knows how to (a) publish a request and park a Future,
    and (b) resolve that Future when __main__.py hands it a decision. It
    has no knowledge of the transport that decision travelled over."""

    def __init__(
        self,
        *,
        ntfy_base_url: str,
        ntfy_topic: str,
        approval_token: str,
        worker_approve_url: str,
        timeout_sec: float,
    ) -> None:
        self._ntfy_base_url = ntfy_base_url.rstrip("/")
        self._ntfy_topic = ntfy_topic
        self._approval_token = approval_token
        self._worker_approve_url = worker_approve_url
        self._timeout_sec = timeout_sec
        self._pending: dict[str, asyncio.Future[ApprovalOutcome]] = {}
        # Overlapping waits count once: this feeds the clock of the run that
        # is paused for them (dispatcher.py), not a per-request statistic.
        self._waited_sec = 0.0
        self._waiting_since: float | None = None

    @property
    def configured(self) -> bool:
        return bool(self._ntfy_topic)

    @property
    def waiting(self) -> bool:
        return bool(self._pending)

    def waited_total(self) -> float:
        """Seconds spent waiting for a decision so far, including right now."""
        current = time.monotonic() - self._waiting_since if self._waiting_since is not None else 0.0
        return self._waited_sec + current

    async def request(self, description: str) -> ApprovalOutcome:
        """Publish a push notification with Approve/Deny action buttons and
        wait up to `timeout_sec` for a decision. Denies on timeout -- a
        pending approval that nobody answers must never resolve to allow."""
        if not self.configured:
            return ApprovalOutcome(False, "not_configured")

        request_id = uuid.uuid4().hex
        future: asyncio.Future[ApprovalOutcome] = asyncio.get_running_loop().create_future()
        if not self._pending:
            self._waiting_since = time.monotonic()
        self._pending[request_id] = future
        try:
            try:
                await self._publish(request_id, description)
            except Exception:
                logging.warning("Could not send the approval request", exc_info=True)
                return ApprovalOutcome(False, "could_not_send")
            return await asyncio.wait_for(future, timeout=self._timeout_sec)
        except TimeoutError:
            return ApprovalOutcome(False, "timeout")
        finally:
            self._pending.pop(request_id, None)
            if not self._pending and self._waiting_since is not None:
                self._waited_sec += time.monotonic() - self._waiting_since
                self._waiting_since = None

    def deny_all(self, reason: str) -> int:
        """End every pending wait as a denial, e.g. because its command was
        stopped or has ended. Returns how many were waiting."""
        denied = 0
        for future in self._pending.values():
            if not future.done():
                future.set_result(ApprovalOutcome(False, reason))
                denied += 1
        return denied

    def resolve(self, request_id: str, approved: bool) -> bool:
        """Called from the main loop when an approval_decision message
        arrives over the WebSocket. Returns False (and logs) if the id
        doesn't match anything pending -- an unmatched approval is not an
        error worth crashing on, but it is worth knowing about (e.g. a
        decision that arrived after the request already timed out)."""
        future = self._pending.get(request_id)
        if future is None or future.done():
            logging.warning("Approval decision for unknown or already-resolved request_id=%s", request_id)
            return False
        future.set_result(ApprovalOutcome(approved, "approved" if approved else "denied"))
        return True

    async def notify(self, message: str, *, title: str = "NOVA") -> bool:
        """Send a plain, action-less push to the same ntfy topic approvals
        use -- no Approve/Deny buttons, nothing to answer, nothing parked
        waiting on it. This is the "you walked away, your thing is done"
        heads-up; the answer itself is spoken on whichever device owns the
        channel and is deliberately NOT duplicated into this message.

        Reuses the approval transport rather than adding a second
        notification integration: the topic, the base URL, and the
        already-proven httpx call are all right here. Returns False (and
        never raises) when unconfigured or on any failure -- a missed
        heads-up must never take down the turn that triggered it."""
        if not self.configured:
            return False
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    self._ntfy_base_url,
                    json={"topic": self._ntfy_topic, "title": title, "message": message, "priority": 3},
                )
                response.raise_for_status()
            return True
        except Exception:
            logging.warning("Could not send the ntfy heads-up %r", message[:60], exc_info=True)
            return False

    async def _publish(self, request_id: str, description: str) -> None:
        payload = {
            "topic": self._ntfy_topic,
            "title": "NOVA needs approval",
            "message": description,
            "priority": 5,
            "actions": [
                self._action("Approve", request_id, approve=True),
                self._action("Deny", request_id, approve=False),
            ],
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(self._ntfy_base_url, json=payload)
            response.raise_for_status()

    def _action(self, label: str, request_id: str, *, approve: bool) -> dict:
        return {
            "action": "http",
            "label": label,
            "url": self._worker_approve_url,
            "method": "POST",
            "headers": {"Authorization": f"Bearer {self._approval_token}"},
            "body": f'{{"id":"{request_id}","decision":"{"approve" if approve else "deny"}"}}',
            "clear": True,
        }
