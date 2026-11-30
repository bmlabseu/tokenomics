"""Raw staging: idempotent collection, and replay with the network unplugged."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet

from identity import api
from identity.models import UserAccount
from vcs import staging, tasks
from vcs.models import Installation, PullRequest, Repository
from vcs.providers import github
from vcs.staging import RawPayload, RawRecord

pytestmark = pytest.mark.django_db

FERNET_KEY = Fernet.generate_key().decode()
WEBHOOK_SECRET = "shhh"
REPO_KEY = "github.com/acme/api"

PR_BODY = {
    "number": 7,
    "title": "Add the thing",
    "state": "open",
    "body": "Generated with Tokenomics",
    "created_at": "2026-02-01T10:00:00Z",
    "updated_at": "2026-02-02T10:00:00Z",
    "closed_at": None,
    "merged_at": None,
    "additions": 12,
    "deletions": 3,
    "changed_files": 2,
    "head": {"ref": "feature/thing"},
    "base": {"ref": "main"},
    "user": {"login": "vbrink", "type": "User"},
}

PR_COMMITS = [
    {
        "sha": "a" * 40,
        "commit": {"author": {"name": "Victor", "email": "victor@acme.example"}},
        "author": {"login": "vbrink", "id": 42, "type": "User"},
    }
]


@pytest.fixture(autouse=True)
def crypto(settings):
    settings.CRYPTOGRAPHY_KEYS = [FERNET_KEY]


@pytest.fixture
def tenant(make_tenant):
    return make_tenant("acme")


@pytest.fixture
def installation(tenant):
    return Installation.objects.create(
        tenant=tenant,
        provider=Installation.Provider.GITHUB,
        external_id="99",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(WEBHOOK_SECRET.encode()),
    )


@pytest.fixture
def repository(tenant, installation):
    return Repository.objects.create(
        tenant=tenant, installation=installation, repo_key=REPO_KEY, default_branch="main"
    )


def collected(installation, endpoint, body, when="2026-02-02T10:00:00+00:00"):
    return RawRecord(
        endpoint=endpoint,
        external_id=github.pull_request_id(installation.pk, REPO_KEY, 7),
        body=body,
        occurred_at=datetime.fromisoformat(when),
    )


@pytest.fixture
def staged(tenant, installation, repository):
    for endpoint, body in (
        (github.ENDPOINT_PULL_REQUEST, PR_BODY),
        (github.ENDPOINT_PULL_COMMITS, PR_COMMITS),
    ):
        staging.store(
            tenant,
            collected(installation, endpoint, body),
            provider=github.PROVIDER,
            connection_id=installation.pk,
        )
    return tenant


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def test_refetching_the_same_entity_updates_one_row(tenant, installation):
    record = collected(installation, github.ENDPOINT_PULL_REQUEST, PR_BODY)
    staging.store(tenant, record, provider="github", connection_id=installation.pk)
    staging.store(
        tenant,
        collected(installation, github.ENDPOINT_PULL_REQUEST, {**PR_BODY, "title": "Renamed"}),
        provider="github",
        connection_id=installation.pk,
    )

    assert RawPayload.objects.count() == 1
    assert RawPayload.objects.get().body["title"] == "Renamed"


def test_an_older_payload_never_overwrites_a_newer_one(tenant, installation):
    """Providers do not guarantee delivery order, and GitHub redelivers on
    purpose. The window a PR is billed over ends at merged_at, so letting an
    old 'opened' body replace a 'merged' one moves money."""
    newer = collected(
        installation,
        github.ENDPOINT_PULL_REQUEST,
        {**PR_BODY, "state": "closed", "merged_at": "2026-02-03T10:00:00Z"},
        when="2026-02-03T10:00:00+00:00",
    )
    older = collected(installation, github.ENDPOINT_PULL_REQUEST, PR_BODY)  # 2026-02-02

    staging.store(tenant, newer, provider="github", connection_id=installation.pk)
    staging.store(tenant, older, provider="github", connection_id=installation.pk)

    row = RawPayload.objects.get()
    assert row.body["merged_at"] == "2026-02-03T10:00:00Z"
    assert row.occurred_at == datetime(2026, 2, 3, 10, 0, tzinfo=UTC)


def test_a_webhook_and_a_backfill_collapse_to_one_row(staged, installation, repository):
    """Same deterministic id from two arrival paths, so one PR, not two."""
    tasks.backfill_replay(repository.tenant_id)
    staging.store(
        repository.tenant,
        collected(installation, github.ENDPOINT_PULL_REQUEST, PR_BODY),
        provider="github",
        connection_id=installation.pk,
    )
    tasks.backfill_replay(repository.tenant_id)

    assert RawPayload.objects.filter(endpoint=github.ENDPOINT_PULL_REQUEST).count() == 1
    assert PullRequest.objects.filter(repository=repository, number=7).count() == 1


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def test_replay_converts_raw_into_domain_rows(staged, repository):
    converted = tasks.backfill_replay(repository.tenant_id)

    assert converted == 2
    pull_request = PullRequest.objects.get(repository=repository, number=7)
    assert pull_request.head_branch == "feature/thing"
    assert pull_request.commit_shas == ["a" * 40]
    # The pairing on the PR's commits is what gives the PR an author.
    assert pull_request.author == api.developer_for(api.user_for_login(repository.tenant, "vbrink"))


def test_replay_makes_no_network_call(staged, repository, monkeypatch):
    """The whole reason raw is persisted first: restatement is free."""

    def explode(*args, **kwargs):
        raise AssertionError("replay must not hit the provider")

    monkeypatch.setattr(github.GitHubClient, "get", explode)
    monkeypatch.setattr(github.GitHubClient, "graphql", explode)

    assert tasks.backfill_replay(repository.tenant_id) == 2


def test_replay_is_deterministic(staged, repository):
    tasks.backfill_replay(repository.tenant_id)
    first = _snapshot(repository)

    tasks.backfill_replay(repository.tenant_id)

    assert _snapshot(repository) == first
    assert PullRequest.objects.count() == 1
    assert UserAccount.objects.count() == 2


def test_replay_honours_the_window(staged, repository):
    assert tasks.backfill_replay(repository.tenant_id, start="2026-03-01T00:00:00+00:00") == 0
    assert PullRequest.objects.count() == 0

    assert tasks.backfill_replay(repository.tenant_id, end="2026-03-01T00:00:00+00:00") == 2
    assert PullRequest.objects.count() == 1


def _snapshot(repository):
    pull_request = PullRequest.objects.get(repository=repository, number=7)
    return (
        pull_request.title,
        pull_request.head_branch,
        pull_request.commit_shas,
        pull_request.author_id,
        sorted(UserAccount.objects.values_list("account__value", "user_id")),
    )


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------


def payload(installation):
    return {
        "action": "opened",
        "installation": {"id": int(installation.external_id)},
        "repository": {"html_url": "https://github.com/acme/api"},
        "pull_request": PR_BODY,
    }


def post(
    client,
    body: dict,
    *,
    secret: str | None = WEBHOOK_SECRET,
    event: str = "pull_request",
    delivery_id: str | None = None,
):
    raw = json.dumps(body).encode()
    headers = {"HTTP_X_GITHUB_EVENT": event}
    if secret is not None:
        digest = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        headers["HTTP_X_HUB_SIGNATURE_256"] = f"sha256={digest}"
    if delivery_id is not None:
        headers["HTTP_X_GITHUB_DELIVERY"] = delivery_id
    return client.post(
        "/api/v1/webhooks/github", data=raw, content_type="application/json", **headers
    )


def test_a_valid_webhook_is_staged_and_accepted(client, installation, repository):
    response = post(client, payload(installation))

    assert response.status_code == 202
    stored = RawPayload.objects.get()
    assert stored.tenant_id == installation.tenant_id
    assert stored.external_id == github.pull_request_id(installation.pk, REPO_KEY, 7)
    assert stored.occurred_at == datetime(2026, 2, 2, 10, 0, tzinfo=UTC)


def test_a_bad_signature_stores_nothing(client, installation, repository):
    response = post(client, payload(installation), secret="wrong")

    assert response.status_code == 401
    assert RawPayload.objects.count() == 0


def test_an_unsigned_webhook_is_refused(client, installation, repository):
    assert post(client, payload(installation), secret=None).status_code == 401


def test_an_unknown_installation_is_indistinguishable_from_a_bad_signature(client, tenant):
    body = {"installation": {"id": 12345}, "repository": {}, "pull_request": PR_BODY}

    assert post(client, body).status_code == 401


def test_a_redelivered_webhook_is_acknowledged_once(client, installation, repository, monkeypatch):
    calls = []
    monkeypatch.setattr("vcs.webhooks.github._enqueue", lambda raw_id: calls.append(raw_id))

    first = post(client, payload(installation), delivery_id="d-1")
    second = post(client, payload(installation), delivery_id="d-1")

    assert first.status_code == second.status_code == 202
    assert second.json()["status"] == "duplicate"
    assert len(calls) == 1
    assert RawPayload.objects.count() == 1


def test_out_of_order_deliveries_never_move_a_pr_backwards(
    client, installation, repository, monkeypatch
):
    monkeypatch.setattr("vcs.webhooks.github._enqueue", lambda raw_id: None)

    def deliver(body, delivery_id):
        assert (
            post(
                client, {**payload(installation), "pull_request": body}, delivery_id=delivery_id
            ).status_code
            == 202
        )
        for raw in RawPayload.objects.all():
            tasks.process(raw)
        return PullRequest.objects.get(repository=repository, number=7)

    opened = deliver(PR_BODY, "d-open")
    assert opened.state == PullRequest.State.OPEN

    merged = deliver(
        {
            **PR_BODY,
            "state": "closed",
            "merged_at": "2026-02-03T10:00:00Z",
            "closed_at": "2026-02-03T10:00:00Z",
            "updated_at": "2026-02-03T10:00:00Z",
        },
        "d-merge",
    )
    assert merged.state == PullRequest.State.MERGED
    assert merged.merged_at == datetime(2026, 2, 3, 10, 0, tzinfo=UTC)

    # A late redelivery of the *original* opened body, with its original updated_at.
    replayed = deliver(PR_BODY, "d-open-late")
    assert replayed.state == PullRequest.State.MERGED
    assert replayed.merged_at == datetime(2026, 2, 3, 10, 0, tzinfo=UTC)

    # A genuine reopen carries a newer updated_at and does move the row.
    reopened = deliver(
        {
            **PR_BODY,
            "state": "open",
            "merged_at": None,
            "closed_at": None,
            "updated_at": "2026-02-04T10:00:00Z",
        },
        "d-reopen",
    )
    assert reopened.state == PullRequest.State.OPEN
    assert reopened.merged_at is None
