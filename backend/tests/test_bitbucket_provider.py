"""Bitbucket, through the pipeline GitLab generalised.

The interesting claims are the four places Bitbucket is not the other two --
envelope pagination, `id` as the number, no merge timestamp, and commit
authorship that is sometimes resolvable -- plus one security claim the other
receivers do not have to make: an unsigned delivery is refused outright.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from cryptography.fernet import Fernet

from vcs import staging, tasks
from vcs.models import Installation, PullRequest, Repository
from vcs.providers import bitbucket
from vcs.staging import RawPayload

pytestmark = pytest.mark.django_db

FERNET_KEY = Fernet.generate_key().decode()
SECRET = "bitbucket-shared-secret"
REPO_KEY = "bitbucket.org/acme/api"

WEBHOOK_URL = "/api/v1/webhooks/bitbucket"

PR_BODY = {
    "id": 7,
    "title": "Add the thing",
    "state": "OPEN",
    "description": "Assisted-by: Claude Code",
    "created_on": "2026-02-01T10:00:00.000000+00:00",
    "updated_on": "2026-02-02T10:00:00.000000+00:00",
    "source": {"branch": {"name": "feature/thing"}},
    "destination": {"branch": {"name": "main"}},
    "author": {"nickname": "vbrink", "display_name": "Victor Brinkhorst"},
    "repository": {"uuid": "{abc-123}"},
}

PR_COMMITS = [
    {
        "hash": "a" * 40,
        "author": {
            "raw": "Victor Brinkhorst <victor@acme.example>",
            "user": {"nickname": "vbrink", "type": "user"},
        },
    },
    # Bitbucket could not match this one to an account.
    {"hash": "b" * 40, "author": {"raw": "Nobody <nobody@example.com>"}},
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
        provider=Installation.Provider.BITBUCKET,
        external_id="5",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"app-password"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(SECRET.encode()),
    )


@pytest.fixture
def repository(tenant, installation):
    return Repository.objects.create(
        tenant=tenant, installation=installation, repo_key=REPO_KEY, default_branch="main"
    )


def hook_payload(**overrides):
    return {
        "repository": {
            "uuid": "{abc-123}",
            "full_name": "acme/api",
            "links": {"html": {"href": "https://bitbucket.org/acme/api"}},
        },
        "actor": {"nickname": "vbrink"},
        "pullrequest": {**PR_BODY, **overrides},
    }


def post(
    client, payload, *, secret=SECRET, event="pullrequest:created", sign=True, delivery_id=None
):
    body = json.dumps(payload).encode()
    headers = {"HTTP_X_EVENT_KEY": event}
    if sign:
        digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers["HTTP_X_HUB_SIGNATURE"] = f"sha256={digest}"
    if delivery_id is not None:
        headers["HTTP_X_REQUEST_UUID"] = delivery_id
    return client.post(WEBHOOK_URL, data=body, content_type="application/json", **headers)


# --- reading Bitbucket's shape ----------------------------------------------


def test_the_number_is_the_id_because_there_is_no_other_counter():
    assert bitbucket.extract_pull_request(PR_BODY).number == 7


def test_the_external_id_is_qualified_so_it_is_actually_unique():
    """An id of 7 repeats in every repository; a GitHub node id does not."""
    record = bitbucket.extract_pull_request(PR_BODY)

    assert record.external_id == "bitbucket:7:{abc-123}"
    # The same number in a different repository must not collide with it.
    other = bitbucket.extract_pull_request({**PR_BODY, "repository": {"uuid": "{def-456}"}})
    assert other.external_id != record.external_id


@pytest.mark.parametrize(
    ("state", "expected"),
    [("OPEN", "open"), ("MERGED", "merged"), ("DECLINED", "closed"), ("SUPERSEDED", "closed")],
)
def test_bitbucket_states_map_onto_the_three_the_domain_knows(state, expected):
    assert bitbucket.extract_pull_request({**PR_BODY, "state": state}).state == expected


def test_a_merged_request_borrows_updated_on_because_there_is_no_merge_time():
    """An upper bound, not the moment. Recorded here because nothing in the
    payload says when the merge happened and the window derives from it."""
    record = bitbucket.extract_pull_request({**PR_BODY, "state": "MERGED"})

    assert record.merged_at is not None
    assert record.merged_at == record.closed_at or record.closed_at is None


def test_the_login_is_the_nickname_and_never_the_display_name():
    """A display name is a human name, not an identifier, and pairing on it
    would attach two different people who happen to share one."""
    record = bitbucket.extract_pull_request(PR_BODY)

    assert record.author_login == "vbrink"


def test_the_marker_is_read_from_the_description():
    record = bitbucket.extract_pull_request(PR_BODY, marker="Assisted-by: Claude Code")

    assert record.has_ai_marker is True


def test_a_resolved_commit_author_becomes_a_pair():
    """Bitbucket does match some commits to accounts, unlike GitLab."""
    pairs = bitbucket.extract_commit_pairs(PR_COMMITS)

    assert len(pairs) == 1
    assert pairs[0].email == "victor@acme.example"
    assert pairs[0].login == "vbrink"


def test_an_unresolved_commit_author_is_dropped_rather_than_paired_with_itself():
    """Pairing an address with itself would look like evidence for the
    strongest rung the ladder has."""
    pairs = bitbucket.extract_commit_pairs([PR_COMMITS[1]])

    assert pairs == []


def test_commit_shas_come_from_hash():
    assert bitbucket.extract_commit_shas(PR_COMMITS) == ["a" * 40, "b" * 40]


def test_a_workspace_path_is_exactly_two_segments():
    assert bitbucket.workspace_repo(REPO_KEY) == "acme/api"

    with pytest.raises(ValueError, match="repo key"):
        bitbucket.workspace_repo("bitbucket.org/acme/team/api")


# --- the pipeline -----------------------------------------------------------


def test_a_bitbucket_payload_reaches_the_bitbucket_convertor(tenant, repository, installation):
    payload = staging.store(
        tenant,
        staging.RawRecord(
            endpoint=bitbucket.ENDPOINT_PULL_REQUEST,
            external_id=bitbucket.pull_request_id(installation.pk, REPO_KEY, 7),
            body=PR_BODY,
        ),
        provider=bitbucket.PROVIDER,
        connection_id=installation.pk,
    )

    assert tasks.process(payload) is True
    pull_request = PullRequest.objects.get(repository=repository, number=7)
    assert pull_request.head_branch == "feature/thing"
    assert pull_request.is_verified


def test_all_three_providers_are_registered():
    from vcs import providers

    assert set(providers.PROVIDERS) == {"github", "gitlab", "bitbucket"}


# --- the webhook ------------------------------------------------------------


def test_a_signed_delivery_is_accepted(client, repository, installation):
    response = post(client, hook_payload())

    assert response.status_code == 202
    assert RawPayload.objects.filter(provider="bitbucket").count() == 1


def test_an_unsigned_delivery_is_refused(client, repository, installation):
    """Bitbucket will happily send webhooks with no secret configured, and
    accepting those means anyone who learns the URL can write pull requests
    into a customer's attribution."""
    response = post(client, hook_payload(), sign=False)

    assert response.status_code == 401
    assert not RawPayload.objects.exists()


def test_a_wrong_signature_is_refused(client, repository, installation):
    response = post(client, hook_payload(), secret="not-the-secret")

    assert response.status_code == 401


def test_a_tampered_body_no_longer_verifies(client, repository, installation):
    """The signature covers the body here, unlike GitLab's bearer token."""
    body = json.dumps(hook_payload()).encode()
    digest = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()

    response = client.post(
        WEBHOOK_URL,
        data=json.dumps(hook_payload(title="Something else")).encode(),
        content_type="application/json",
        HTTP_X_HUB_SIGNATURE=f"sha256={digest}",
        HTTP_X_EVENT_KEY="pullrequest:created",
    )

    assert response.status_code == 401


def test_an_unknown_repository_answers_exactly_like_a_bad_signature(client, installation):
    unknown = post(client, hook_payload()).json()
    bad = post(client, hook_payload(), secret="wrong").json()

    assert unknown == bad


def test_the_delivery_lands_on_the_tenant_whose_secret_verified(
    client, repository, installation, make_tenant
):
    other = make_tenant("globex")
    other_installation = Installation.objects.create(
        tenant=other,
        provider=Installation.Provider.BITBUCKET,
        external_id="6",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"x"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"globex-secret"),
    )
    Repository.objects.create(tenant=other, installation=other_installation, repo_key=REPO_KEY)

    post(client, hook_payload(), secret="globex-secret")

    assert RawPayload.objects.get(provider="bitbucket").tenant_id == other.pk


def test_a_merge_event_is_handled(client, repository, installation):
    """`fulfilled` is Bitbucket's word for merged, and it changes the state the
    attribution window is derived from."""
    response = post(client, hook_payload(state="MERGED"), event="pullrequest:fulfilled")

    assert response.status_code == 202
    assert RawPayload.objects.get(provider="bitbucket").body["state"] == "MERGED"


def test_an_event_we_do_not_handle_is_acknowledged_and_dropped(client, repository, installation):
    response = post(client, hook_payload(), event="repo:push")

    assert response.status_code == 202
    assert not RawPayload.objects.exists()


def test_the_repository_travels_so_the_external_id_stays_unique(client, repository, installation):
    post(client, hook_payload())

    assert RawPayload.objects.get(provider="bitbucket").body["repository"]["uuid"] == "{abc-123}"


def test_a_redelivered_webhook_is_acknowledged_once(client, repository, installation, monkeypatch):
    calls = []
    monkeypatch.setattr("vcs.webhooks.bitbucket._enqueue", lambda raw_id: calls.append(raw_id))

    first = post(client, hook_payload(), delivery_id="d-1")
    second = post(client, hook_payload(), delivery_id="d-1")

    assert first.status_code == second.status_code == 202
    assert second.json()["status"] == "duplicate"
    assert len(calls) == 1
    assert RawPayload.objects.count() == 1
