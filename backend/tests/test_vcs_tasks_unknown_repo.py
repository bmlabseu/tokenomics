"""BUG-05: a webhook for a repository we have not discovered yet is kept in
staging and warned about, never silently dropped -- and once the repository
exists, `replay_unprocessed_payloads` is what turns that wait into a real
`PullRequest`."""

from __future__ import annotations

import logging

import pytest
from cryptography.fernet import Fernet

from vcs import staging, tasks
from vcs.models import Installation, PullRequest, Repository
from vcs.providers import github

pytestmark = pytest.mark.django_db

FERNET_KEY = Fernet.generate_key().decode()
REPO_KEY = "github.com/acme/api"

PR_BODY = {
    "number": 7,
    "node_id": "PR_kwDOtest7",
    "title": "Add the thing",
    "state": "open",
    "created_at": "2026-02-01T10:00:00Z",
    "updated_at": "2026-02-02T10:00:00Z",
    "closed_at": None,
    "merged_at": None,
    "head": {"ref": "feature/thing"},
    "base": {"ref": "main"},
    "user": {"login": "vbrink"},
}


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
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"shhh"),
    )


def _stage(tenant, installation) -> staging.RawPayload:
    return staging.store(
        tenant,
        staging.RawRecord(
            endpoint=github.ENDPOINT_PULL_REQUEST,
            external_id=github.pull_request_id(installation.pk, REPO_KEY, 7),
            body=PR_BODY,
        ),
        provider=github.PROVIDER,
        connection_id=installation.pk,
    )


def test_a_delivery_for_an_unknown_repository_is_kept_and_warned_about(
    tenant, installation, caplog
):
    payload = _stage(tenant, installation)

    with caplog.at_level(logging.WARNING, logger="vcs.tasks"):
        result = tasks.process(payload)

    assert result is False
    assert any("kept in staging" in record.message for record in caplog.records)
    # Never dropped: the row is still there for the next sweep to pick up.
    assert staging.RawPayload.objects.filter(pk=payload.pk).exists()


def test_discovering_the_repository_lets_the_replay_finish_the_job(tenant, installation):
    payload = _stage(tenant, installation)
    assert tasks.process(payload) is False
    assert PullRequest.objects.count() == 0

    Repository.objects.create(
        tenant=tenant, installation=installation, repo_key=REPO_KEY, default_branch="main"
    )

    processed = tasks.replay_unprocessed_payloads(tenant.pk, github.PROVIDER)

    assert processed == 1
    pull_request = PullRequest.objects.get(number=7)
    assert pull_request.head_branch == "feature/thing"
    assert pull_request.is_verified
