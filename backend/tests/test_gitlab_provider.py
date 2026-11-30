"""GitLab, through the same pipeline GitHub goes through.

The pipeline was written around one provider and had it hardcoded in fifteen
places. So the claims here are in two halves: that GitLab's own shape is read
correctly, and that the generalised dispatch still sends each payload to the
provider that produced it.

The webhook half carries the security claim. GitLab authenticates with a shared
secret in a header rather than an HMAC over the body, and sends no installation
id, so the receiver has to work out which tenant a delivery belongs to from the
token alone -- and must not become an oracle while doing it.
"""

from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet

from vcs import staging, tasks
from vcs.models import Installation, PullRequest, Repository
from vcs.providers import gitlab
from vcs.staging import RawPayload

pytestmark = pytest.mark.django_db

FERNET_KEY = Fernet.generate_key().decode()
SECRET = "gitlab-shared-secret"
REPO_KEY = "gitlab.com/acme/platform/api"

WEBHOOK_URL = "/api/v1/webhooks/gitlab"

MR_BODY = {
    "id": 918_273,
    "iid": 7,
    "title": "Add the thing",
    "state": "opened",
    "description": "Assisted-by: Claude Code",
    "created_at": "2026-02-01T10:00:00Z",
    "updated_at": "2026-02-02T10:00:00Z",
    "merged_at": None,
    "closed_at": None,
    "source_branch": "feature/thing",
    "target_branch": "main",
    "author": {"username": "vbrink"},
}

MR_COMMITS = [
    {"id": "a" * 40, "author_email": "victor@acme.example", "author_name": "Victor"},
    {"id": "b" * 40, "author_email": "victor@acme.example", "author_name": "Victor"},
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
        provider=Installation.Provider.GITLAB,
        external_id="7",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"glpat-token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(SECRET.encode()),
    )


@pytest.fixture
def repository(tenant, installation):
    return Repository.objects.create(
        tenant=tenant, installation=installation, repo_key=REPO_KEY, default_branch="main"
    )


def hook_payload(action="open", **overrides):
    # A real webhook's `object_attributes` carries `author_id` and no `author`
    # -- the resolved author only appears on the REST object. Dropping it here
    # keeps the fixture honest about what the receiver actually has to work
    # with; leaving it in would let the receiver pass by accident.
    attributes = {k: v for k, v in MR_BODY.items() if k != "author"}
    attributes.update({"author_id": 1234, "action": action, **overrides})
    return {
        "object_kind": "merge_request",
        "project": {
            "id": 33,
            "git_http_url": "https://gitlab.com/acme/platform/api.git",
            "web_url": "https://gitlab.com/acme/platform/api",
        },
        "user": {"username": "vbrink"},
        "object_attributes": attributes,
    }


def post(client, payload, *, token=SECRET, event="Merge Request Hook", delivery_id=None):
    headers = {"HTTP_X_GITLAB_TOKEN": token, "HTTP_X_GITLAB_EVENT": event}
    if delivery_id is not None:
        headers["HTTP_X_GITLAB_EVENT_UUID"] = delivery_id
    return client.post(
        WEBHOOK_URL,
        data=json.dumps(payload),
        content_type="application/json",
        **headers,
    )


# --- reading GitLab's shape -------------------------------------------------


def test_the_number_is_the_iid_a_human_would_recognise():
    """`id` is unique across the instance and matches no link anyone can follow."""
    record = gitlab.extract_pull_request(MR_BODY)

    assert record.number == 7
    assert record.external_id == "918273"


def test_the_global_id_is_what_proves_it_exists():
    """`is_verified` gates attribution on external_id, so it wants the id that
    is unique instance-wide rather than within one project."""
    record = gitlab.extract_pull_request({**MR_BODY, "iid": 1, "id": 555})

    assert record.external_id == "555"
    assert record.number == 1


@pytest.mark.parametrize(
    ("state", "expected"),
    [("opened", "open"), ("locked", "open"), ("closed", "closed"), ("merged", "merged")],
)
def test_gitlab_states_map_onto_the_three_the_domain_knows(state, expected):
    assert gitlab.extract_pull_request({**MR_BODY, "state": state}).state == expected


def test_a_merged_request_is_merged_even_when_it_says_closed():
    """Merged is the fact that decides whether the work reached the base branch."""
    record = gitlab.extract_pull_request(
        {**MR_BODY, "state": "closed", "merged_at": "2026-02-03T10:00:00Z"}
    )

    assert record.state == "merged"


def test_the_marker_is_read_from_the_description():
    """GitLab calls it description; GitHub calls it body."""
    record = gitlab.extract_pull_request(MR_BODY, marker="Assisted-by: Claude Code")

    assert record.has_ai_marker is True


def test_commit_pairs_are_empty_rather_than_invented():
    """GitLab resolves no account for a commit author, so the strongest rung
    gets nothing. Pairing an email with itself would manufacture evidence."""
    assert gitlab.extract_commit_pairs(MR_COMMITS) == []


def test_commit_shas_come_from_id_not_sha():
    assert gitlab.extract_commit_shas(MR_COMMITS) == ["a" * 40, "b" * 40]


def test_a_nested_group_path_survives_into_the_api_path():
    """GitLab groups nest arbitrarily; GitHub is always exactly owner/name."""
    assert gitlab.project_path(REPO_KEY) == "acme%2Fplatform%2Fapi"


def test_a_repo_key_with_no_namespace_is_refused():
    with pytest.raises(ValueError, match="repo key"):
        gitlab.project_path("gitlab.com")


# --- the generalised dispatch -----------------------------------------------


def test_a_gitlab_payload_reaches_the_gitlab_convertor(tenant, repository, installation):
    """The pipeline had GitHub hardcoded; this is the claim that it no longer does."""
    payload = staging.store(
        tenant,
        staging.RawRecord(
            endpoint=gitlab.ENDPOINT_PULL_REQUEST,
            external_id=gitlab.pull_request_id(installation.pk, REPO_KEY, 7),
            body=MR_BODY,
        ),
        provider=gitlab.PROVIDER,
        connection_id=installation.pk,
    )

    assert tasks.process(payload) is True
    pull_request = PullRequest.objects.get(repository=repository, number=7)
    assert pull_request.head_branch == "feature/thing"
    assert pull_request.is_verified


def test_the_two_providers_do_not_collide_on_one_repo_key(tenant, repository, installation):
    """Endpoint names are shared across providers on purpose. The raw table's
    key carries the provider, which is what keeps them apart."""
    for provider in ("github", "gitlab"):
        staging.store(
            tenant,
            staging.RawRecord(
                endpoint="pull_request", external_id="same-id", body={"iid": 1, "number": 1}
            ),
            provider=provider,
            connection_id=installation.pk,
        )

    assert RawPayload.objects.filter(external_id="same-id").count() == 2


def test_an_unknown_provider_is_refused_rather_than_guessed():
    with pytest.raises(ValueError, match="unknown VCS provider"):
        from vcs import providers

        providers.get("perforce")


# --- the webhook ------------------------------------------------------------


def test_a_valid_delivery_is_accepted_and_stored(client, repository, installation):
    response = post(client, hook_payload())

    assert response.status_code == 202
    assert RawPayload.objects.filter(provider="gitlab", endpoint="pull_request").count() == 1


def test_the_stored_body_is_the_merge_request_and_not_the_envelope(
    client, repository, installation
):
    post(client, hook_payload())

    body = RawPayload.objects.get(provider="gitlab").body
    assert body["iid"] == 7
    assert "object_kind" not in body


def test_a_wrong_token_is_refused(client, repository, installation):
    response = post(client, hook_payload(), token="not-the-secret")

    assert response.status_code == 401
    assert not RawPayload.objects.exists()


def test_a_missing_token_is_refused(client, repository, installation):
    response = client.post(
        WEBHOOK_URL,
        data=json.dumps(hook_payload()),
        content_type="application/json",
        HTTP_X_GITLAB_EVENT="Merge Request Hook",
    )

    assert response.status_code == 401


def test_a_project_we_do_not_know_is_refused_the_same_way(client, installation):
    """No repository means no candidate installation, so the token can never
    match -- and the answer must not distinguish that from a wrong secret."""
    known = post(client, hook_payload(), token="wrong").json()
    unknown = post(client, hook_payload()).json()

    assert known == unknown


def test_another_tenants_secret_does_not_admit_a_delivery(client, repository, make_tenant):
    """Two tenants can hold the same repo key. The token decides which, and a
    token that belongs to neither admits nothing."""
    other = make_tenant("globex")
    Installation.objects.create(
        tenant=other,
        provider=Installation.Provider.GITLAB,
        external_id="8",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"x"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"globex-secret"),
    )

    response = post(client, hook_payload(), token="globex-secret")

    # globex has no repository with this key, so it is not a candidate.
    assert response.status_code == 401


def test_the_delivery_lands_on_the_tenant_whose_secret_verified(
    client, repository, installation, make_tenant
):
    other = make_tenant("globex")
    other_installation = Installation.objects.create(
        tenant=other,
        provider=Installation.Provider.GITLAB,
        external_id="8",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"x"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"globex-secret"),
    )
    Repository.objects.create(tenant=other, installation=other_installation, repo_key=REPO_KEY)

    post(client, hook_payload(), token="globex-secret")

    assert RawPayload.objects.get(provider="gitlab").tenant_id == other.pk


def test_an_event_we_do_not_handle_is_acknowledged_and_dropped(client, repository, installation):
    """202 rather than 4xx: GitLab retries on failure, and a push hook will
    never become interesting no matter how many times it arrives."""
    response = post(client, hook_payload(), event="Push Hook")

    assert response.status_code == 202
    assert not RawPayload.objects.exists()


def test_opening_records_the_actor_as_the_author(client, repository, installation):
    post(client, hook_payload(action="open"))

    assert RawPayload.objects.get(provider="gitlab").body["author"]["username"] == "vbrink"


def test_a_later_update_does_not_claim_the_actor_is_the_author(client, repository, installation):
    """On an update the actor is whoever touched it last, which is a different
    person from the author often enough to matter. `convert.pull_request`
    never blanks an author it already has, so leaving it out costs a delay."""
    post(client, hook_payload(action="update"))

    assert "author" not in RawPayload.objects.get(provider="gitlab").body


def test_a_redelivered_webhook_is_acknowledged_once(client, repository, installation, monkeypatch):
    calls = []
    monkeypatch.setattr("vcs.webhooks.gitlab._enqueue", lambda raw_id: calls.append(raw_id))

    first = post(client, hook_payload(), delivery_id="d-1")
    second = post(client, hook_payload(), delivery_id="d-1")

    assert first.status_code == second.status_code == 202
    assert second.json()["status"] == "duplicate"
    assert len(calls) == 1
    assert RawPayload.objects.count() == 1


def test_a_malformed_body_is_a_400(client, repository, installation):
    response = client.post(
        WEBHOOK_URL,
        data="not json",
        content_type="application/json",
        HTTP_X_GITLAB_TOKEN=SECRET,
        HTTP_X_GITLAB_EVENT="Merge Request Hook",
    )

    assert response.status_code == 400
