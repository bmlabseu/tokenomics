"""GitHub webhook receiver: verify, persist raw, 202, process async.

Tenant comes from the installation whose secret verified the signature, never
from the payload -- the body is an assertion by an untrusted party until the
HMAC checks out.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from connectors.secrets import SecretUnavailable, decrypt
from vcs import staging
from vcs.matching import normalize_repo_key
from vcs.models import Installation
from vcs.providers import github
from vcs.staging import RawRecord

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "HTTP_X_HUB_SIGNATURE_256"
EVENT_HEADER = "HTTP_X_GITHUB_EVENT"

HANDLED_EVENTS = frozenset({"pull_request", "pull_request_review"})


@csrf_exempt
@require_POST
def receive(request: HttpRequest) -> HttpResponse:
    raw_body = request.body
    try:
        payload = json.loads(raw_body)
    except ValueError:
        return JsonResponse({"detail": "malformed payload"}, status=400)

    installation = _installation(payload)
    if installation is None or not _verify(request, raw_body, installation):
        # Identical response either way: a distinguishable one turns the
        # endpoint into an installation-existence oracle.
        return JsonResponse({"detail": "signature verification failed"}, status=401)

    event = request.META.get(EVENT_HEADER, "")
    if event not in HANDLED_EVENTS:
        return JsonResponse({"status": "ignored", "event": event}, status=202)

    record = _record(payload, installation)
    if record is None:
        return JsonResponse({"status": "ignored", "event": event}, status=202)

    delivery_id = request.META.get("HTTP_X_GITHUB_DELIVERY", "")
    if not staging.remember_delivery(
        installation.tenant, provider=github.PROVIDER, delivery_id=delivery_id
    ):
        # Already accepted this exact delivery: acknowledge so the provider
        # stops retrying, and do nothing -- a second pass is a replay.
        return JsonResponse({"status": "duplicate", "delivery_id": delivery_id}, status=202)

    stored = staging.store(
        installation.tenant,
        record,
        provider=github.PROVIDER,
        connection_id=installation.pk,
    )
    _enqueue(stored.pk)
    return JsonResponse({"status": "accepted", "raw_id": stored.pk}, status=202)


def _installation(payload: dict) -> Installation | None:
    external_id = str((payload.get("installation") or {}).get("id") or "")
    if not external_id:
        return None
    return (
        Installation.objects.select_related("tenant")
        .filter(provider=Installation.Provider.GITHUB, external_id=external_id)
        .first()
    )


def _verify(request: HttpRequest, body: bytes, installation: Installation) -> bool:
    signature = request.META.get(SIGNATURE_HEADER, "")
    if not signature.startswith("sha256="):
        return False
    try:
        secret = decrypt(installation.webhook_secret_encrypted)
    except SecretUnavailable:
        logger.warning("No webhook secret for installation %s", installation.pk)
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.removeprefix("sha256="))


def _record(payload: dict, installation: Installation) -> RawRecord | None:
    pull_request = payload.get("pull_request")
    repository = payload.get("repository") or {}
    url = repository.get("html_url") or repository.get("clone_url") or ""
    repo_key = normalize_repo_key(url) if url else None
    if not pull_request or not repo_key:
        return None

    return RawRecord(
        endpoint=github.ENDPOINT_PULL_REQUEST,
        external_id=github.pull_request_id(installation.pk, repo_key, pull_request["number"]),
        body=pull_request,
        occurred_at=github.parse_timestamp(pull_request.get("updated_at")),
    )


def _enqueue(raw_id: int) -> None:
    from vcs.tasks import process_raw

    try:
        process_raw.delay(raw_id)
    except Exception:
        # The row is already durable; a broker outage must not turn a delivered
        # webhook into a 5xx that GitHub will replay.
        logger.warning("Could not enqueue raw payload %s", raw_id, exc_info=True)
