"""Send queued events to outbound webhooks.

Each delivery is a POST of the event as JSON with these headers:
  X-FirstResponder-Event       event type, e.g. incident.declared
  X-FirstResponder-Delivery    delivery ID (unique per event per webhook; use it to de-duplicate)
  X-FirstResponder-Timestamp   Unix seconds when this attempt was sent
  X-FirstResponder-Signature   "v1=" + hex HMAC-SHA256(secret, "v1:<timestamp>:<body>")

Any 2xx answer counts as delivered. Anything else is retried after 30s, 2m,
10m, 1h and 6h, then marked failed. Deliveries are queued in the database,
so a restart loses nothing."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from .events import payload_from_stored

log = logging.getLogger(__name__)

RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10), timedelta(hours=1),
                timedelta(hours=6))
USER_AGENT = "FirstResponder-Webhooks/1"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), b"v1:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    return "v1=" + digest


def verify(secret: str, timestamp: str, body: bytes, signature: str, *, now: float, tolerance: int = 300) -> bool:
    """For receivers (and tests): check a delivery's signature and freshness."""
    try:
        fresh = abs(now - int(timestamp)) <= tolerance
    except ValueError:
        return False
    return fresh and hmac.compare_digest(sign(secret, timestamp, body), signature or "")


class WebhookDispatcher:
    def __init__(self, repo, targets: dict[str, tuple[str, str]], *, session=None,
                 clock: Callable[[], datetime] | None = None, timeout: float = 10.0, private=()):
        """targets: webhook name -> (url, secret). private: names of webhooks allowed
        to reach a private-network address; every other one must be on the public internet."""
        from .outbound import guarded_session

        self.repo = repo
        self.targets = targets
        self.private = set(private)
        self.session = session if session is not None else guarded_session()
        self.session_private = session if session is not None else guarded_session(allow_private_network=True)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.timeout = timeout
        self._stop = threading.Event()

    def deliver_due(self) -> int:
        """Attempt every delivery that is due. Returns how many were attempted."""
        due = self.repo.due_deliveries(self.clock())
        for delivery, event in due:
            self._attempt(delivery, event)
        return len(due)

    def _attempt(self, delivery, event) -> None:
        now = self.clock()
        attempts = delivery.attempts + 1
        target = self.targets.get(delivery.webhook)
        if target is None:
            self.repo.finish_delivery(delivery.id, status="failed", attempts=attempts, next_attempt_at=now,
                                      last_error="this webhook is no longer configured")
            return
        url, secret = target
        body = json.dumps(payload_from_stored(event), separators=(",", ":"), sort_keys=True).encode()
        timestamp = str(int(now.timestamp()))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-FirstResponder-Event": event.type,
            "X-FirstResponder-Delivery": str(delivery.id),
            "X-FirstResponder-Timestamp": timestamp,
            "X-FirstResponder-Signature": sign(secret, timestamp, body),
        }
        try:
            session = self.session_private if delivery.webhook in self.private else self.session
            resp = session.post(url, data=body, headers=headers, timeout=self.timeout, allow_redirects=False)
            ok, error = 200 <= resp.status_code < 300, f"HTTP {resp.status_code}"
        except Exception as exc:  # network errors, timeouts
            ok, error = False, f"{type(exc).__name__}: {exc}"
        if ok:
            self.repo.finish_delivery(delivery.id, status="delivered", attempts=attempts, next_attempt_at=now)
        elif attempts > len(RETRY_DELAYS):
            log.warning("Webhook %s gave up on event %s: %s", delivery.webhook, event.id, error)
            self.repo.finish_delivery(delivery.id, status="failed", attempts=attempts, next_attempt_at=now,
                                      last_error=error)
        else:
            self.repo.finish_delivery(delivery.id, status="pending", attempts=attempts,
                                      next_attempt_at=now + RETRY_DELAYS[attempts - 1], last_error=error)

    def run_forever(self, interval: float = 2.0) -> None:
        while not self._stop.is_set():
            try:
                self.deliver_due()
            except Exception:
                log.exception("Webhook dispatcher pass failed")
            self._stop.wait(interval)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run_forever, name="webhook-dispatcher", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
