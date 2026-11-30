"""Delivering one notification to one target, and logging that it happened.

Three delivery shapes share one entry point (`deliver`) so a caller -- the
digest task, the budget evaluator, and the `/test` endpoint alike -- never
has to branch on `target.kind` itself.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import random
import time
from dataclasses import dataclass

import httpx
from django.utils import timezone

from common import mail
from notifications.models import Notification, NotificationTarget

logger = logging.getLogger(__name__)

# Mirrors connectors.retry's shape (retryable status codes, capped exponential
# backoff with jitter) without importing it: that module is scoped to
# authenticated vendor GETs and raises its own exception hierarchy, which is
# the wrong shape for "post one webhook, log the outcome, never raise into a
# beat task". Same numbers, so an operator watching either path sees the same
# retry cadence.
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 5
BASE_DELAY = 1.0
MAX_DELAY = 60.0

SIGNATURE_HEADER = "X-Tokenomics-Signature"


@dataclass(frozen=True)
class DeliveryResult:
    success: bool
    error: str = ""


def _sleep(attempt: int) -> None:
    delay = min(BASE_DELAY * 2**attempt, MAX_DELAY)
    time.sleep(delay * (0.5 + random.random() / 2))  # noqa: S311 -- jitter, not crypto


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """HMAC-SHA256 over `timestamp.body`, the same shape Stripe/GitHub use --
    the timestamp is signed alongside the body so a captured request cannot be
    replayed indefinitely, and a receiver is expected to reject one whose
    timestamp is stale even though this sender does not enforce that itself."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return mac.hexdigest()


def _post_with_retry(url: str, body: bytes, headers: dict[str, str]) -> DeliveryResult:
    last_error = ""
    for attempt in range(MAX_ATTEMPTS):
        try:
            response = httpx.post(url, content=body, headers=headers, timeout=10.0)
        except httpx.TransportError as exc:
            last_error = str(exc)
        else:
            if response.status_code < 400:
                return DeliveryResult(success=True)
            if response.status_code not in RETRY_STATUS:
                return DeliveryResult(success=False, error=f"{response.status_code} from {url}")
            last_error = f"{response.status_code} from {url}"

        if attempt < MAX_ATTEMPTS - 1:
            _sleep(attempt)

    return DeliveryResult(
        success=False, error=f"failed after {MAX_ATTEMPTS} attempts: {last_error}"
    )


def _deliver_email(target: NotificationTarget, subject: str, body: str) -> DeliveryResult:
    mail.send(to=target.address, subject=subject, body=body)
    # common.mail.send fails silently by design (a courtesy email must not
    # fail the request that triggered it) and logs a warning on drop, so
    # there is no return value here to distinguish sent-but-bounced from
    # actually-sent. Treated as success at this layer; SMTP-level failure
    # visibility is the warning log, not this row.
    return DeliveryResult(success=True)


def _deliver_webhook(target: NotificationTarget, subject: str, body: str) -> DeliveryResult:
    payload = json.dumps({"subject": subject, "body": body}).encode()
    headers = {"Content-Type": "application/json"}
    secret = target.get_secret()
    if secret:
        timestamp = str(int(time.time()))
        headers[SIGNATURE_HEADER] = f"t={timestamp},v1={sign(secret, timestamp, payload)}"
    return _post_with_retry(target.address, payload, headers)


def _deliver_slack(target: NotificationTarget, subject: str, body: str) -> DeliveryResult:
    payload = json.dumps({"text": f"*{subject}*\n{body}"}).encode()
    return _post_with_retry(target.address, payload, {"Content-Type": "application/json"})


_DELIVERERS = {
    NotificationTarget.Kind.EMAIL: _deliver_email,
    NotificationTarget.Kind.WEBHOOK: _deliver_webhook,
    NotificationTarget.Kind.SLACK: _deliver_slack,
}


def deliver(
    target: NotificationTarget, subject: str, body: str, *, kind: str, rule=None
) -> Notification:
    """Send, and record exactly one append-only log row regardless of outcome.

    A failed delivery is still logged -- a budget alert that silently never
    reached anyone is a worse failure mode than one visibly marked `success=False`
    in a log an admin can read.
    """
    deliverer = _DELIVERERS[target.kind]
    result = deliverer(target, subject, body)

    digest = hashlib.sha256(f"{subject}\n{body}".encode()).hexdigest()
    return Notification.objects.create(
        tenant=target.tenant,
        rule=rule,
        target=target,
        target_label=f"{target.kind}:{target.address}",
        kind=kind,
        payload_digest=digest,
        success=result.success,
        error=result.error,
    )


def mark_fired(rule) -> None:
    rule.last_fired_at = timezone.now()
    rule.save(update_fields=["last_fired_at"])
