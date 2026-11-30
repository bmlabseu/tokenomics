"""Repository discovery: `list_repositories`/`register_webhook` per provider,
the `discover_repositories` task that ties them together, the nightly
installation sweep, and the GitLab OAuth callback -- the pieces that make
"connect a code host" actually populate anything.
"""

from __future__ import annotations

import json

import httpx
import pytest
from cryptography.fernet import Fernet
from django.core import signing

from accounts.models import Role
from connectors.secrets import decrypt
from vcs import tasks
from vcs.models import Installation, Repository
from vcs.providers import bitbucket, github, gitlab

pytestmark = pytest.mark.django_db

FERNET_KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def crypto(settings):
    settings.CRYPTOGRAPHY_KEYS = [FERNET_KEY]


@pytest.fixture
def tenant(make_tenant):
    return make_tenant("acme")


@pytest.fixture
def gitlab_installation(tenant):
    return Installation.objects.create(
        tenant=tenant,
        provider=Installation.Provider.GITLAB,
        external_id="7",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"glpat-token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"secret"),
    )


@pytest.fixture
def bitbucket_installation(tenant):
    return Installation.objects.create(
        tenant=tenant,
        provider=Installation.Provider.BITBUCKET,
        external_id="acme",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"victor:app-pass"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"secret"),
    )


def _mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# GitHub: list_repositories
# ---------------------------------------------------------------------------


def test_github_list_repositories_walks_the_envelope_not_a_bare_array():
    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        if page == "1":
            return httpx.Response(
                200,
                json={
                    "repositories": [
                        {
                            "html_url": "https://github.com/acme/api",
                            "default_branch": "main",
                            "id": 1,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"repositories": []})

    client = github.GitHubClient("ghs_token", http=_mock_client(handler))
    rows = list(github.list_repositories(client, "99"))

    assert rows == [("github.com/acme/api", "main", "1")]


def test_github_list_repositories_skips_a_repo_with_no_url():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"repositories": [{"id": 1, "default_branch": "main"}]})

    client = github.GitHubClient("ghs_token", http=_mock_client(handler))
    assert list(github.list_repositories(client, "99")) == []


# ---------------------------------------------------------------------------
# GitLab: list_repositories, register_webhook
# ---------------------------------------------------------------------------


def test_gitlab_list_repositories_scopes_to_membership_at_developer_and_above():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json=[
                {
                    "web_url": "https://gitlab.com/acme/platform/api",
                    "default_branch": "main",
                    "id": 33,
                }
            ],
        )

    client = gitlab.GitLabClient("token", http=_mock_client(handler))
    rows = list(gitlab.list_repositories(client, "unused"))

    assert rows == [("gitlab.com/acme/platform/api", "main", "33")]
    assert captured["params"]["membership"] == "true"
    assert captured["params"]["min_access_level"] == "30"


def test_gitlab_register_webhook_creates_a_hook_when_none_exists():
    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        posted.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 1})

    client = gitlab.GitLabClient("token", http=_mock_client(handler))
    created = gitlab.register_webhook(
        client, "33", "https://tokenomics.example/api/v1/webhooks/gitlab", "shh"
    )

    assert created is True
    assert posted == [
        {
            "url": "https://tokenomics.example/api/v1/webhooks/gitlab",
            "token": "shh",
            "merge_requests_events": True,
        }
    ]


def test_gitlab_register_webhook_is_idempotent():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "a hook that already exists must never be re-posted"
        return httpx.Response(
            200, json=[{"url": "https://tokenomics.example/api/v1/webhooks/gitlab"}]
        )

    client = gitlab.GitLabClient("token", http=_mock_client(handler))
    created = gitlab.register_webhook(
        client, "33", "https://tokenomics.example/api/v1/webhooks/gitlab", "shh"
    )

    assert created is False


# ---------------------------------------------------------------------------
# Bitbucket: list_repositories, register_webhook, probe_workspace, auth
# ---------------------------------------------------------------------------


def test_bitbucket_list_repositories_reads_the_next_envelope():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "values": [
                    {
                        "links": {"html": {"href": "https://bitbucket.org/acme/api"}},
                        "mainbranch": {"name": "main"},
                        "uuid": "{abc-123}",
                    }
                ]
            },
        )

    client = bitbucket.BitbucketClient("victor:app-pass", http=_mock_client(handler))
    rows = list(bitbucket.list_repositories(client, "acme"))

    assert rows == [("bitbucket.org/acme/api", "main", "{abc-123}")]


def test_bitbucket_register_webhook_signs_with_the_given_secret_and_the_right_events():
    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"values": []})
        posted.append(json.loads(request.content))
        return httpx.Response(201, json={})

    client = bitbucket.BitbucketClient("victor:app-pass", http=_mock_client(handler))
    created = bitbucket.register_webhook(
        client, "acme/api", "https://tokenomics.example/api/v1/webhooks/bitbucket", "shh"
    )

    assert created is True
    assert posted[0]["secret"] == "shh"
    assert set(posted[0]["events"]) == {
        "pullrequest:created",
        "pullrequest:updated",
        "pullrequest:fulfilled",
        "pullrequest:rejected",
    }


def test_bitbucket_probe_workspace_reflects_the_status_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if "good" in str(request.url) else 401, json={})

    client = bitbucket.BitbucketClient("victor:app-pass", http=_mock_client(handler))

    assert bitbucket.probe_workspace(client, "good") is True
    assert bitbucket.probe_workspace(client, "bad") is False


def test_bitbucket_uses_basic_auth_for_username_colon_app_password():
    client = bitbucket.BitbucketClient("victor:app-pass")
    assert client.headers["Authorization"].startswith("Basic ")

    bare = bitbucket.BitbucketClient("a-bearer-token-with-no-colon")
    assert bare.headers["Authorization"] == "Bearer a-bearer-token-with-no-colon"


# ---------------------------------------------------------------------------
# discover_repositories
# ---------------------------------------------------------------------------


def test_discover_repositories_creates_rows_registers_hooks_and_backfills(
    gitlab_installation, monkeypatch
):
    monkeypatch.setattr(
        gitlab,
        "list_repositories",
        lambda client, ext: iter([("gitlab.com/acme/api", "main", "33")]),
    )
    registered = []
    monkeypatch.setattr(
        gitlab,
        "register_webhook",
        lambda client, project_id, url, secret: (
            registered.append((project_id, url, secret)) or True
        ),
    )
    queued = []
    monkeypatch.setattr(tasks.collect_pull_requests, "delay", lambda *a, **k: queued.append(a))

    count = tasks.discover_repositories(gitlab_installation.pk)

    assert count == 1
    repo = Repository.objects.get(tenant=gitlab_installation.tenant, repo_key="gitlab.com/acme/api")
    assert repo.installation_id == gitlab_installation.pk
    assert repo.default_branch == "main"
    assert registered == [("33", "http://localhost:8000/api/v1/webhooks/gitlab", "secret")]
    assert queued == [(repo.pk, queued[0][1])]

    gitlab_installation.refresh_from_db()
    assert gitlab_installation.last_synced_at is not None
    assert gitlab_installation.last_error == ""


def test_discover_repositories_for_bitbucket_addresses_by_workspace_repo(
    bitbucket_installation, monkeypatch
):
    monkeypatch.setattr(
        bitbucket,
        "list_repositories",
        lambda client, ext: iter([("bitbucket.org/acme/api", "main", "{uuid}")]),
    )
    registered = []
    monkeypatch.setattr(
        bitbucket,
        "register_webhook",
        lambda client, repo_full_name, url, secret: registered.append(repo_full_name) or True,
    )
    monkeypatch.setattr(tasks.collect_pull_requests, "delay", lambda *a, **k: None)

    tasks.discover_repositories(bitbucket_installation.pk)

    # Bitbucket addresses hooks by "workspace/repo", not the uuid
    # `list_repositories` yields -- `workspace_repo` derives it from the repo
    # key that was just stored, not from the provider's own id.
    assert registered == ["acme/api"]


def test_discover_repositories_records_last_error_and_reraises_on_failure(
    gitlab_installation, monkeypatch
):
    def boom(client, ext):
        raise RuntimeError("gitlab is down")
        yield  # pragma: no cover -- makes this a generator, never reached

    monkeypatch.setattr(gitlab, "list_repositories", boom)

    with pytest.raises(RuntimeError, match="gitlab is down"):
        tasks.discover_repositories(gitlab_installation.pk)

    gitlab_installation.refresh_from_db()
    assert "gitlab is down" in gitlab_installation.last_error
    assert gitlab_installation.last_synced_at is None


def test_discover_repositories_replays_a_delivery_that_was_kept_in_staging(
    gitlab_installation, monkeypatch
):
    """BUG-05's other half: discovery is what turns a kept-in-staging delivery
    into an actual PullRequest, not just a warning."""
    from vcs import staging

    staging.store(
        gitlab_installation.tenant,
        staging.RawRecord(
            endpoint=gitlab.ENDPOINT_PULL_REQUEST,
            external_id=gitlab.pull_request_id(gitlab_installation.pk, "gitlab.com/acme/api", 7),
            body={
                "id": 918273,
                "iid": 7,
                "title": "x",
                "state": "opened",
                "created_at": "2026-02-01T10:00:00Z",
                "updated_at": "2026-02-02T10:00:00Z",
                "source_branch": "feature/x",
                "target_branch": "main",
            },
        ),
        provider=gitlab.PROVIDER,
        connection_id=gitlab_installation.pk,
    )
    monkeypatch.setattr(
        gitlab,
        "list_repositories",
        lambda client, ext: iter([("gitlab.com/acme/api", "main", "33")]),
    )
    monkeypatch.setattr(gitlab, "register_webhook", lambda *a, **k: True)
    monkeypatch.setattr(tasks.collect_pull_requests, "delay", lambda *a, **k: None)

    tasks.discover_repositories(gitlab_installation.pk)

    from vcs.models import PullRequest

    assert PullRequest.objects.filter(repository__repo_key="gitlab.com/acme/api", number=7).exists()


def test_sweep_installations_queues_discovery_for_every_installation(
    gitlab_installation, bitbucket_installation, monkeypatch
):
    calls = []
    monkeypatch.setattr(tasks.discover_repositories, "delay", lambda pk: calls.append(pk))

    queued = tasks.sweep_installations()

    assert queued == 2
    assert set(calls) == {gitlab_installation.pk, bitbucket_installation.pk}


# ---------------------------------------------------------------------------
# The GitLab OAuth client: manual token vs. OAuth blob, and refresh
# ---------------------------------------------------------------------------


def test_gitlab_client_for_installation_treats_a_plain_token_as_a_bearer_string(
    gitlab_installation,
):
    client = tasks._client_for_installation(gitlab_installation)
    assert client.token == "glpat-token"
    assert client.api_root == gitlab.API_ROOT


def test_gitlab_client_for_installation_reads_an_oauth_blob(tenant):
    from connectors.secrets import encrypt

    installation = Installation.objects.create(
        tenant=tenant,
        provider=Installation.Provider.GITLAB,
        external_id="900",
        credentials_encrypted=encrypt(
            json.dumps(
                {
                    "base_url": "https://gitlab.self-hosted.example",
                    "access_token": "oauth-token",
                    "refresh_token": "refresh-token",
                    "expires_at": "2099-01-01T00:00:00+00:00",
                }
            )
        ),
        webhook_secret_encrypted=encrypt("secret"),
    )

    client = tasks._client_for_installation(installation)

    assert client.token == "oauth-token"
    assert client.api_root == "https://gitlab.self-hosted.example/api/v4"


def test_gitlab_client_for_installation_refreshes_an_expiring_token(tenant, monkeypatch, settings):
    from connectors.secrets import encrypt

    settings.GITLAB_OAUTH_CLIENT_ID = "client-id"
    settings.GITLAB_OAUTH_CLIENT_SECRET = "client-secret"
    installation = Installation.objects.create(
        tenant=tenant,
        provider=Installation.Provider.GITLAB,
        external_id="901",
        credentials_encrypted=encrypt(
            json.dumps(
                {
                    "base_url": "https://gitlab.com",
                    "access_token": "old-token",
                    "refresh_token": "refresh-token",
                    "expires_at": "2020-01-01T00:00:00+00:00",  # long expired
                }
            )
        ),
        webhook_secret_encrypted=encrypt("secret"),
    )

    def fake_post(url, data=None, **kwargs):
        assert url == "https://gitlab.com/oauth/token"
        assert data["grant_type"] == "refresh_token"
        assert data["refresh_token"] == "refresh-token"
        return httpx.Response(
            200,
            json={"access_token": "new-token", "refresh_token": "new-refresh", "expires_in": 7200},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    client = tasks._client_for_installation(installation)

    assert client.token == "new-token"
    installation.refresh_from_db()
    stored = json.loads(decrypt(installation.credentials_encrypted))
    assert stored["access_token"] == "new-token"
    assert stored["refresh_token"] == "new-refresh"


# ---------------------------------------------------------------------------
# GitLab OAuth install start / callback
# ---------------------------------------------------------------------------


@pytest.fixture
def admin(make_user, make_member, tenant):
    user = make_user("admin@acme.example")
    make_member(user, tenant, Role.ADMIN)
    return user


@pytest.fixture
def as_admin(client, admin):
    client.force_login(admin)
    return client


def test_gitlab_start_is_503_when_not_configured(as_admin, settings):
    settings.GITLAB_OAUTH_CLIENT_ID = ""
    response = as_admin.get("/api/v1/orgs/acme/settings/installations/gitlab/start")
    assert response.status_code == 503


def test_gitlab_start_mints_a_state_and_the_authorise_url(as_admin, settings):
    settings.GITLAB_OAUTH_CLIENT_ID = "client-id"
    response = as_admin.get("/api/v1/orgs/acme/settings/installations/gitlab/start")

    assert response.status_code == 200
    url = response.json()["url"]
    assert url.startswith("https://gitlab.com/oauth/authorize?")
    assert "scope=api" in url
    assert "client_id=client-id" in url


def test_gitlab_start_accepts_a_self_managed_base_url(as_admin, settings):
    settings.GITLAB_OAUTH_CLIENT_ID = "client-id"
    response = as_admin.get(
        "/api/v1/orgs/acme/settings/installations/gitlab/start?base_url=https://gitlab.corp.example"
    )
    assert response.json()["url"].startswith("https://gitlab.corp.example/oauth/authorize?")


def _gitlab_state(tenant, user, base_url="https://gitlab.com"):
    return signing.dumps({"t": tenant.pk, "u": user.pk, "b": base_url}, salt="vcs.gitlab.install")


def test_gitlab_callback_exchanges_the_code_and_creates_the_installation(
    as_admin, admin, tenant, settings, monkeypatch
):
    settings.GITLAB_OAUTH_CLIENT_ID = "client-id"
    settings.GITLAB_OAUTH_CLIENT_SECRET = "client-secret"
    calls = []
    monkeypatch.setattr("vcs.views.discover_repositories.delay", lambda pk: calls.append(pk))

    def fake_post(url, data=None, timeout=None):
        assert url == "https://gitlab.com/oauth/token"
        return httpx.Response(
            200,
            json={"access_token": "gl-token", "refresh_token": "gl-refresh", "expires_in": 7200},
            request=httpx.Request("POST", url),
        )

    def fake_get(url, headers=None, timeout=None):
        assert url == "https://gitlab.com/api/v4/user"
        return httpx.Response(
            200, json={"id": 4242, "username": "vbrink"}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr("vcs.views.httpx.post", fake_post)
    monkeypatch.setattr("vcs.views.httpx.get", fake_get)

    state = _gitlab_state(tenant, admin)
    response = as_admin.get(f"/api/v1/vcs/gitlab/callback?code=abc&state={state}")

    assert response.status_code == 302
    assert "connected=gitlab" in response["Location"]

    installation = Installation.objects.get(
        provider=Installation.Provider.GITLAB, external_id="4242"
    )
    assert installation.tenant_id == tenant.pk
    assert installation.display_name == "vbrink"
    stored = json.loads(decrypt(installation.credentials_encrypted))
    assert stored["access_token"] == "gl-token"
    assert calls == [installation.pk]


def test_gitlab_callback_without_a_code_is_a_400(as_admin, admin, tenant):
    state = _gitlab_state(tenant, admin)
    response = as_admin.get(f"/api/v1/vcs/gitlab/callback?state={state}")
    assert response.status_code == 400


def test_gitlab_callback_surfaces_a_502_when_the_token_exchange_fails(
    as_admin, admin, tenant, settings, monkeypatch
):
    settings.GITLAB_OAUTH_CLIENT_ID = "client-id"
    settings.GITLAB_OAUTH_CLIENT_SECRET = "client-secret"

    def fake_post(url, data=None, timeout=None):
        request = httpx.Request("POST", url)
        return httpx.Response(400, json={"error": "invalid_grant"}, request=request)

    monkeypatch.setattr("vcs.views.httpx.post", fake_post)

    state = _gitlab_state(tenant, admin)
    response = as_admin.get(f"/api/v1/vcs/gitlab/callback?code=bad&state={state}")

    assert response.status_code == 502


def test_gitlab_callback_conflict_never_names_the_other_tenant(
    as_admin, admin, tenant, make_tenant, settings, monkeypatch
):
    other = make_tenant("globex")
    Installation.objects.create(
        tenant=other,
        provider=Installation.Provider.GITLAB,
        external_id="4242",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"x"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"y"),
    )
    settings.GITLAB_OAUTH_CLIENT_ID = "client-id"
    settings.GITLAB_OAUTH_CLIENT_SECRET = "client-secret"

    def fake_post(url, data=None, timeout=None):
        return httpx.Response(
            200, json={"access_token": "t", "expires_in": 7200}, request=httpx.Request("POST", url)
        )

    def fake_get(url, headers=None, timeout=None):
        return httpx.Response(
            200, json={"id": 4242, "username": "x"}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr("vcs.views.httpx.post", fake_post)
    monkeypatch.setattr("vcs.views.httpx.get", fake_get)

    state = _gitlab_state(tenant, admin)
    response = as_admin.get(f"/api/v1/vcs/gitlab/callback?code=abc&state={state}")

    assert response.status_code == 409
    assert "globex" not in json.dumps(response.json())


# ---------------------------------------------------------------------------
# Bitbucket create: probed before it is ever saved
# ---------------------------------------------------------------------------


def test_bitbucket_create_is_refused_with_400_when_the_probe_fails(as_admin, monkeypatch):
    monkeypatch.setattr("vcs.views.providers.bitbucket.probe_workspace", lambda client, slug: False)

    response = as_admin.post(
        "/api/v1/orgs/acme/settings/installations",
        data=json.dumps({"provider": "bitbucket", "external_id": "acme", "credentials": "u:p"}),
        content_type="application/json",
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Bitbucket rejected these credentials."
    assert not Installation.objects.filter(provider="bitbucket").exists()


def test_bitbucket_create_succeeds_when_the_probe_passes(as_admin, monkeypatch):
    monkeypatch.setattr("vcs.views.providers.bitbucket.probe_workspace", lambda client, slug: True)
    monkeypatch.setattr("vcs.views.discover_repositories.delay", lambda *a, **k: None)

    response = as_admin.post(
        "/api/v1/orgs/acme/settings/installations",
        data=json.dumps(
            {"provider": "bitbucket", "external_id": "acme", "credentials": "victor:app-pass"}
        ),
        content_type="application/json",
    )

    assert response.status_code == 201
    installation = Installation.objects.get(provider="bitbucket", external_id="acme")
    assert decrypt(installation.credentials_encrypted) == "victor:app-pass"


# ---------------------------------------------------------------------------
# Repositories-per-installation and the provider descriptor endpoint
# ---------------------------------------------------------------------------


def test_installation_repositories_lists_only_that_installations_repositories(
    as_admin, gitlab_installation, tenant
):
    Repository.objects.create(
        tenant=tenant, installation=gitlab_installation, repo_key="gitlab.com/acme/api"
    )
    Repository.objects.create(tenant=tenant, repo_key="gitlab.com/acme/unrelated")

    response = as_admin.get(
        f"/api/v1/orgs/acme/settings/installations/{gitlab_installation.pk}/repositories"
    )

    assert response.status_code == 200
    repos = response.json()["repositories"]
    assert [r["repo_key"] for r in repos] == ["gitlab.com/acme/api"]


def test_installation_repositories_404s_for_a_foreign_installation(as_admin, tenant, make_tenant):
    other = make_tenant("globex")
    other_installation = Installation.objects.create(
        tenant=other,
        provider=Installation.Provider.GITLAB,
        external_id="1",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"x"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(b"y"),
    )

    response = as_admin.get(
        f"/api/v1/orgs/acme/settings/installations/{other_installation.pk}/repositories"
    )

    assert response.status_code == 404


def test_provider_descriptors_report_configured_state_from_settings(as_admin, settings):
    settings.GITHUB_APP_ID = "123"
    settings.GITHUB_APP_PRIVATE_KEY = "pem"
    settings.GITLAB_OAUTH_CLIENT_ID = ""

    response = as_admin.get("/api/v1/orgs/acme/settings/installations/providers")

    assert response.status_code == 200
    by_provider = {row["provider"]: row for row in response.json()["providers"]}
    assert by_provider["github"]["configured"] is True
    assert by_provider["gitlab"]["configured"] is False
    assert by_provider["bitbucket"]["configured"] is True
    assert by_provider["github"]["webhook_url"].endswith("/api/v1/webhooks/github")
