"""GitLab webhook receiver: verify token, persist raw, 202, process async.

Two things differ from GitHub, and both change how the receiver has to work.

**The secret is a bearer token, not a signature.** GitLab sends the configured
secret verbatim in `X-Gitlab-Token` rather than an HMAC over the body. So the
comparison is constant-time equality, the body is not authenticated at all, and
anyone who can read the header can replay it. That is GitLab's design and not
something this can fix; what it can do is refuse to leak which secret was close.

**There is no installation id in the payload.** GitHub tells us which
installation delivered the event; GitLab does not. So the tenant is found the
only way that is sound: normalise the project URL to a repo key, take every
installation that has a repository with that key, and let the token decide
which one. A token match *is* the authentication, so the installation whose
secret verifies is the tenant -- the same rule GitHub's receiver follows, and
never the project id in the body, which is an assertion by an untrusted party.

Both failure paths answer identically. A distinguishable response turns the
endpoint into an oracle for which projects we are configured to receive.
"""

from __future__ import annotations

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
from vcs.providers import gitlab
from vcs.staging import RawRecord

logger = logging.getLogger(__name__)

# The header GitLab puts the shared secret in. Named for the header, not a
# credential of ours -- there is nothing secret in this file.
TOKEN_HEADER = "HTTP_X_GITLAB_TOKEN"  # noqa: S105
EVENT_HEADER = "HTTP_X_GITLAB_EVENT"

HANDLED_EVENTS = frozenset({"Merge Request Hook"})

# The actions on which the payload's `user` is reliably the merge request's
# author rather than whoever touched it last. On any other action the field is
# left unset and the nightly REST sweep fills it in -- `convert.pull_request`
# never blanks an author it already has, so an unknown author here costs a
# delay and not a correction.
AUTHOR_IS_ACTOR = frozenset({"open", "reopen"})


@csrf_exempt
@require_POST
def receive(request: HttpRequest) -> HttpResponse:
    try:
        payload = json.loads(request.body)
    except ValueError:
        return JsonResponse({"detail": "malformed payload"}, status=400)

    installation = _installation(request, payload)
    if installation is None:
        return JsonResponse({"detail": "token verification failed"}, status=401)

    event = request.META.get(EVENT_HEADER, "")
    if event not in HANDLED_EVENTS:
        return JsonResponse({"status": "ignored", "event": event}, status=202)

    record = _record(payload, installation)
    if record is None:
        return JsonResponse({"status": "ignored", "event": event}, status=202)

    delivery_id = request.META.get("HTTP_X_GITLAB_EVENT_UUID", "")
    if not staging.remember_delivery(
        installation.tenant, provider=gitlab.PROVIDER, delivery_id=delivery_id
    ):
        # Already accepted this exact delivery: acknowledge so the provider
        # stops retrying, and do nothing -- a second pass is a replay.
        return JsonResponse({"status": "duplicate", "delivery_id": delivery_id}, status=202)

    stored = staging.store(
        installation.tenant,
        record,
        provider=gitlab.PROVIDER,
        connection_id=installation.pk,
    )
    _enqueue(stored.pk)
    return JsonResponse({"status": "accepted", "raw_id": stored.pk}, status=202)


def _installation(request: HttpRequest, payload: dict) -> Installation | None:
    """The installation whose secret matches the token on this delivery.

    Narrowed by repo key first so the comparison runs over the handful of
    installations that could plausibly have sent it, rather than every
    installation in the database.
    """
    token = request.META.get(TOKEN_HEADER, "")
    repo_key = _repo_key(payload)
    if not token or not repo_key:
        return None

    candidates = (
        Installation.objects.filter(
            provider=Installation.Provider.GITLAB,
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
        # compare_digest, not ==: a plain comparison returns as soon as it finds
        # a differing byte, and the time it took is a measurement of how much of
        # the secret the caller guessed.
        if hmac.compare_digest(secret, token):
            return installation
    return None


def _repo_key(payload: dict) -> str | None:
    project = payload.get("project") or {}
    # git_http_url first: it is the clone URL, which is what a developer's
    # `origin` remote holds, so it normalises to the same key the hook sends.
    url = project.get("git_http_url") or project.get("web_url") or ""
    return normalize_repo_key(url) if url else None


def _record(payload: dict, installation: Installation) -> RawRecord | None:
    attributes = payload.get("object_attributes") or {}
    repo_key = _repo_key(payload)
    if not attributes.get("iid") or not repo_key:
        return None

    body = dict(attributes)
    # The REST shape carries `author.username`; the webhook carries an
    # `author_id` we cannot resolve and a top-level `user` who is whoever
    # triggered the event. They are the same person only when the event is the
    # merge request being opened.
    if attributes.get("action") in AUTHOR_IS_ACTOR:
        username = (payload.get("user") or {}).get("username")
        if username:
            body["author"] = {"username": username}

    return RawRecord(
        endpoint=gitlab.ENDPOINT_PULL_REQUEST,
        external_id=gitlab.pull_request_id(installation.pk, repo_key, attributes["iid"]),
        body=body,
        occurred_at=gitlab.parse_timestamp(attributes.get("updated_at")),
    )


def _enqueue(raw_id: int) -> None:
    from vcs.tasks import process_raw

    try:
        process_raw.delay(raw_id)
    except Exception:
        # A broker outage must not lose the delivery: the row is already
        # stored, and the nightly sweep replays from raw.
        logger.exception("Could not enqueue raw payload %s", raw_id)
