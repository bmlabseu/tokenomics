"""Bitbucket webhook receiver: verify signature, persist raw, 202, process async.

Bitbucket signs the body with HMAC-SHA256 when a secret is configured, the same
scheme GitHub uses -- but like GitLab it sends no installation id, so the tenant
is found the same way the GitLab receiver finds it: narrow to installations
holding a repository with that key, then let the signature decide which. A
signature match is the authentication.

**An unsigned delivery is refused.** Bitbucket Cloud will happily send webhooks
with no secret configured at all, and accepting those would mean anyone who
learns the URL can write pull requests into a customer's attribution. There is
no version of that worth the convenience, so a delivery without a verifiable
signature is answered exactly like one with a wrong signature.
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
from vcs.providers import bitbucket
from vcs.staging import RawRecord

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "HTTP_X_HUB_SIGNATURE"
EVENT_HEADER = "HTTP_X_EVENT_KEY"

# `fulfilled` is Bitbucket's word for merged and `rejected` for declined. Both
# change the state the attribution window is derived from, so both are handled.
HANDLED_EVENTS = frozenset(
    {
        "pullrequest:created",
        "pullrequest:updated",
        "pullrequest:fulfilled",
        "pullrequest:rejected",
    }
)

# The actions on which the payload's actor is reliably the pull request's
# author. Bitbucket does include `pullrequest.author`, unlike GitLab, so this is
# only a fallback for a payload that omitted it.
AUTHOR_IS_ACTOR = frozenset({"pullrequest:created"})


@csrf_exempt
@require_POST
def receive(request: HttpRequest) -> HttpResponse:
    raw_body = request.body
    try:
        payload = json.loads(raw_body)
    except ValueError:
        return JsonResponse({"detail": "malformed payload"}, status=400)

    installation = _installation(request, raw_body, payload)
    if installation is None:
        # Identical for a wrong signature, a missing one, and a repository we
        # do not know. A distinguishable answer is an oracle.
        return JsonResponse({"detail": "signature verification failed"}, status=401)

    event = request.META.get(EVENT_HEADER, "")
    if event not in HANDLED_EVENTS:
        return JsonResponse({"status": "ignored", "event": event}, status=202)

    record = _record(payload, installation, event)
    if record is None:
        return JsonResponse({"status": "ignored", "event": event}, status=202)

    delivery_id = request.META.get("HTTP_X_REQUEST_UUID", "")
    if not staging.remember_delivery(
        installation.tenant, provider=bitbucket.PROVIDER, delivery_id=delivery_id
    ):
        # Already accepted this exact delivery: acknowledge so the provider
        # stops retrying, and do nothing -- a second pass is a replay.
        return JsonResponse({"status": "duplicate", "delivery_id": delivery_id}, status=202)

    stored = staging.store(
        installation.tenant,
        record,
        provider=bitbucket.PROVIDER,
        connection_id=installation.pk,
    )
    _enqueue(stored.pk)
    return JsonResponse({"status": "accepted", "raw_id": stored.pk}, status=202)


def _installation(request: HttpRequest, body: bytes, payload: dict) -> Installation | None:
    signature = request.META.get(SIGNATURE_HEADER, "")
    repo_key = _repo_key(payload)
    if not signature.startswith("sha256=") or not repo_key:
        return None
    offered = signature.removeprefix("sha256=")

    candidates = (
        Installation.objects.filter(
            provider=Installation.Provider.BITBUCKET,
            repository__repo_key=repo_key,
        )
        .select_related("tenant")
        .distinct()
    )

    for installation in candidates:
        try:
            secret = decrypt(installation.webhook_secret_encrypted)
        except SecretUnavailable:
            logger.warning("No webhook secret for installation %s", installation.pk)
            continue
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, offered):
            return installation
    return None


def _repo_key(payload: dict) -> str | None:
    repository = payload.get("repository") or {}
    url = ((repository.get("links") or {}).get("html") or {}).get("href") or ""
    if not url and repository.get("full_name"):
        # No links block on some older payload shapes; the workspace/name pair
        # plus the known host is the same key.
        url = f"https://bitbucket.org/{repository['full_name']}"
    return normalize_repo_key(url) if url else None


def _record(payload: dict, installation: Installation, event: str) -> RawRecord | None:
    pull_request = payload.get("pullrequest") or {}
    repo_key = _repo_key(payload)
    if not pull_request.get("id") or not repo_key:
        return None

    body = dict(pull_request)
    # Carried through so `extract_pull_request` can build an external id that is
    # unique beyond the per-repository number.
    body.setdefault("repository", payload.get("repository") or {})
    if not body.get("author") and event in AUTHOR_IS_ACTOR:
        actor = payload.get("actor") or {}
        if actor.get("nickname"):
            body["author"] = {"nickname": actor["nickname"]}

    return RawRecord(
        endpoint=bitbucket.ENDPOINT_PULL_REQUEST,
        external_id=bitbucket.pull_request_id(installation.pk, repo_key, pull_request["id"]),
        body=body,
        occurred_at=bitbucket.parse_timestamp(pull_request.get("updated_on")),
    )


def _enqueue(raw_id: int) -> None:
    from vcs.tasks import process_raw

    try:
        process_raw.delay(raw_id)
    except Exception:
        # A broker outage must not lose the delivery: the row is already
        # stored, and the nightly sweep replays from raw.
        logger.exception("Could not enqueue raw payload %s", raw_id)
