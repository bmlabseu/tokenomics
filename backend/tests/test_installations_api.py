"""Connecting a code host from the product: create, list, delete, rotate, and
the GitHub App install callback.

Model after `test_onboarding.py` (fixtures, `force_login`) and
`test_staging.py` (the `crypto` autouse fixture, and how an `Installation` and
`Repository` are built by hand for a webhook test).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from django.core import signing

from accounts.models import Role
from connectors.secrets import decrypt
from vcs.models import Installation, PullRequest, Repository

pytestmark = pytest.mark.django_db

FERNET_KEY = Fernet.generate_key().decode()
GITHUB_SALT = "vcs.github.install"


@pytest.fixture(autouse=True)
def crypto(settings):
    settings.CRYPTOGRAPHY_KEYS = [FERNET_KEY]


@pytest.fixture
def tenant_a(make_tenant):
    return make_tenant("acme")


@pytest.fixture
def tenant_b(make_tenant):
    return make_tenant("globex")


@pytest.fixture
def admin(make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    return user


@pytest.fixture
def as_admin(client, admin):
    client.force_login(admin)
    return client


@pytest.fixture
def member(make_user, make_member, tenant_a):
    user = make_user("dev@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    return user


@pytest.fixture
def as_member(client, member):
    client.force_login(member)
    return client


@pytest.fixture
def admin_b(make_user, make_member, tenant_b):
    user = make_user("admin@globex.example")
    make_member(user, tenant_b, Role.ADMIN)
    return user


@pytest.fixture
def as_admin_b(client, admin_b):
    client.force_login(admin_b)
    return client


INSTALLATIONS_URL = "/api/v1/orgs/acme/settings/installations"


def _post_json(client, url, body):
    return client.post(url, data=json.dumps(body), content_type="application/json")


@pytest.fixture(autouse=True)
def no_discovery(monkeypatch):
    """Every test in this file exercises the API surface, not the discovery
    task -- it gets its own coverage in test_vcs_tasks_unknown_repo.py."""
    monkeypatch.setattr("vcs.tasks.discover_repositories.delay", lambda *a, **k: None)
    monkeypatch.setattr("vcs.views.discover_repositories.delay", lambda *a, **k: None)


def test_admin_creates_a_gitlab_installation_and_sees_the_secret_once(as_admin):
    response = _post_json(
        as_admin,
        INSTALLATIONS_URL,
        {
            "provider": "gitlab",
            "external_id": "42",
            "credentials": "glpat-abc123",
            "display_name": "acme-platform",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["webhook_secret"]
    assert body["webhook_url"].endswith("/api/v1/webhooks/gitlab")
    assert "credentials" not in body["installation"]
    assert "webhook_secret_encrypted" not in body["installation"]

    listing = as_admin.get(INSTALLATIONS_URL).json()
    assert len(listing["installations"]) == 1
    row = listing["installations"][0]
    assert row["display_name"] == "acme-platform"
    assert "webhook_secret" not in row
    assert "credentials" not in row
    assert "credentials_encrypted" not in row


def test_a_plain_member_cannot_create_or_list_installations(as_member):
    create = _post_json(
        as_member,
        INSTALLATIONS_URL,
        {"provider": "gitlab", "external_id": "1", "credentials": "x"},
    )
    listing = as_member.get(INSTALLATIONS_URL)

    assert create.status_code == 403
    assert listing.status_code == 403


def test_an_installation_bound_to_another_tenant_is_refused_with_409(tenant_a, as_admin_b):
    Installation.objects.create(
        tenant=tenant_a,
        provider=Installation.Provider.GITLAB,
        external_id="42",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"secret"),
    )

    response = _post_json(
        as_admin_b,
        "/api/v1/orgs/globex/settings/installations",
        {"provider": "gitlab", "external_id": "42", "credentials": "some-other-token"},
    )

    assert response.status_code == 409
    body_text = json.dumps(response.json())
    assert "acme" not in body_text.lower()
    assert tenant_a.name.lower() not in body_text.lower()


def test_rotate_secret_invalidates_the_old_one(as_admin, tenant_a):
    old_secret = "the-old-secret"
    installation = Installation.objects.create(
        tenant=tenant_a,
        provider=Installation.Provider.GITLAB,
        external_id="7",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"glpat-token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(old_secret.encode()),
    )
    Repository.objects.create(
        tenant=tenant_a,
        installation=installation,
        repo_key="gitlab.com/acme/platform/api",
        default_branch="main",
    )

    rotate = as_admin.post(
        f"/api/v1/orgs/acme/settings/installations/{installation.pk}/rotate-secret"
    )
    assert rotate.status_code == 200
    new_secret = rotate.json()["webhook_secret"]
    assert new_secret != old_secret

    payload = _gitlab_webhook_payload()

    old_response = _post_gitlab_webhook(as_admin, payload, old_secret)
    assert old_response.status_code == 401

    new_response = _post_gitlab_webhook(as_admin, payload, new_secret)
    assert new_response.status_code == 202


def _gitlab_webhook_payload() -> dict:
    return {
        "object_kind": "merge_request",
        "project": {
            "id": 33,
            "git_http_url": "https://gitlab.com/acme/platform/api.git",
            "web_url": "https://gitlab.com/acme/platform/api",
        },
        "user": {"username": "vbrink"},
        "object_attributes": {
            "id": 918273,
            "iid": 7,
            "title": "Add the thing",
            "state": "opened",
            "created_at": "2026-02-01T10:00:00Z",
            "updated_at": "2026-02-02T10:00:00Z",
            "merged_at": None,
            "closed_at": None,
            "source_branch": "feature/thing",
            "target_branch": "main",
            "author_id": 1234,
            "action": "open",
        },
    }


def _post_gitlab_webhook(client, payload: dict, token: str):
    return client.post(
        "/api/v1/webhooks/gitlab",
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_X_GITLAB_TOKEN=token,
        HTTP_X_GITLAB_EVENT="Merge Request Hook",
    )


def test_delete_keeps_repositories_but_unlinks_them(as_admin, tenant_a):
    installation = Installation.objects.create(
        tenant=tenant_a,
        provider=Installation.Provider.GITLAB,
        external_id="7",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"glpat-token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"secret"),
    )
    repository = Repository.objects.create(
        tenant=tenant_a, installation=installation, repo_key="gitlab.com/acme/api"
    )
    pull_request = PullRequest.objects.create(
        tenant=tenant_a,
        repository=repository,
        number=1,
        external_id="555",
        head_branch="feature/x",
        base_branch="main",
        state=PullRequest.State.OPEN,
        opened_at=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
    )

    response = as_admin.delete(f"/api/v1/orgs/acme/settings/installations/{installation.pk}")

    assert response.status_code == 204
    repository.refresh_from_db()
    assert repository.installation is None
    assert PullRequest.objects.filter(pk=pull_request.pk).exists()


def test_credentials_are_stored_encrypted(as_admin, tenant_a):
    response = _post_json(
        as_admin,
        INSTALLATIONS_URL,
        {"provider": "gitlab", "external_id": "9", "credentials": "glpat-super-secret"},
    )
    assert response.status_code == 201

    installation = Installation.objects.get(tenant=tenant_a, external_id="9")
    assert b"glpat-super-secret" not in bytes(installation.credentials_encrypted)
    assert decrypt(installation.credentials_encrypted) == "glpat-super-secret"


def test_deleting_a_foreign_tenants_installation_is_a_404(as_admin_b, tenant_a):
    installation = Installation.objects.create(
        tenant=tenant_a,
        provider=Installation.Provider.GITLAB,
        external_id="7",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"secret"),
    )

    response = as_admin_b.delete(f"/api/v1/orgs/globex/settings/installations/{installation.pk}")

    assert response.status_code == 404
    assert Installation.objects.filter(pk=installation.pk).exists()


# ---------------------------------------------------------------------------
# The GitHub App install callback
# ---------------------------------------------------------------------------


def _signed_state(tenant_id: int, user_id: int) -> str:
    return signing.dumps({"t": tenant_id, "u": user_id}, salt=GITHUB_SALT)


def test_github_callback_rejects_tampered_or_expired_state(as_admin, admin, tenant_a, monkeypatch):
    state = _signed_state(tenant_a.pk, admin.pk)

    tampered = as_admin.get(f"/api/v1/vcs/github/callback?installation_id=1&state={state}x")
    assert tampered.status_code == 400

    monkeypatch.setattr("vcs.views.STATE_MAX_AGE_SECONDS", -1)
    expired = as_admin.get(f"/api/v1/vcs/github/callback?installation_id=1&state={state}")
    assert expired.status_code == 400


def test_github_callback_binds_only_to_the_tenant_in_state_and_only_for_its_admin(
    client, admin, tenant_a, tenant_b
):
    # admin belongs to tenant A, but the state claims tenant B.
    wrong_tenant_state = _signed_state(tenant_b.pk, admin.pk)
    client.force_login(admin)
    response = client.get(
        f"/api/v1/vcs/github/callback?installation_id=1&state={wrong_tenant_state}"
    )
    assert response.status_code == 404

    client.logout()
    own_state = _signed_state(tenant_a.pk, admin.pk)
    anonymous = client.get(f"/api/v1/vcs/github/callback?installation_id=1&state={own_state}")
    # Never 500; matches the tolerance `test_onboarding.py` already uses for
    # an anonymous request against an `IsAuthenticated` view (DRF's choice
    # between 401 and 403 here depends on which authenticator classes are
    # configured, not on anything this view controls).
    assert anonymous.status_code in (401, 403, 302)


def test_github_callback_creates_the_installation_and_queues_discovery(
    as_admin, admin, tenant_a, monkeypatch
):
    calls = []
    monkeypatch.setattr("vcs.views.discover_repositories.delay", lambda pk: calls.append(pk))
    monkeypatch.setattr("vcs.views._github_account_login", lambda installation_id: "acme-org")

    state = _signed_state(tenant_a.pk, admin.pk)
    response = as_admin.get(
        f"/api/v1/vcs/github/callback?installation_id=555&setup_action=install&state={state}"
    )

    assert response.status_code == 302
    assert "/settings" in response["Location"]
    assert "connected=github" in response["Location"]

    installation = Installation.objects.get(
        provider=Installation.Provider.GITHUB, external_id="555"
    )
    assert installation.tenant_id == tenant_a.pk
    assert installation.display_name == "acme-org"
    assert calls == [installation.pk]

    # Re-delivering the same setup_action must not double-create.
    response = as_admin.get(
        f"/api/v1/vcs/github/callback"
        f"?installation_id=555&setup_action=install&state={_signed_state(tenant_a.pk, admin.pk)}"
    )
    assert response.status_code == 302
    assert Installation.objects.filter(provider="github", external_id="555").count() == 1
