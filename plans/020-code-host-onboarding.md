# Plan 020: An organisation can connect GitHub, GitLab or Bitbucket from the product, and pull requests start arriving

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/vcs backend/config/settings/base.py backend/config/urls.py backend/tests/test_staging.py backend/tests/test_gitlab_provider.py backend/tests/test_bitbucket_provider.py web/src/views/OnboardingView.vue web/src/views/SettingsView.vue web/src/api/queries.ts web/src/api/types.ts web/src/router/index.ts`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: L (seven milestones; each is independently shippable)
- **Risk**: MED-HIGH — this is a credential-handling and tenant-binding path; a mis-bound installation is a cross-tenant data leak
- **Depends on**: none (plan 007 — webhook ordering/replay — is independent but should land in the same release, because this plan is what makes real deliveries arrive)
- **Category**: direction
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

Tokenomics's headline claim is "what did that pull request cost". Pull requests
reach the product only through `vcs.Installation` rows: all three webhook
receivers look an installation up and drop the delivery when none matches,
and every collector task needs one to authenticate. Outside the test suite,
**nothing creates an `Installation`** — no endpoint, no admin page, no
management command. A real operator can install the GitHub App on their org
today and every delivery is discarded with a 401; `PullRequestsView.vue` stays
empty; the only way to see a populated PR view is `make demo`.

After this plan an owner or admin can connect a code host from the product,
repositories are discovered and backfilled, webhooks verify against a secret
the product generated, and a webhook for a not-yet-seen repository is logged
and retried instead of silently dropped.

## Current state

Files and their roles:

- `backend/vcs/models.py` — `Installation`, `Repository`, `PullRequest`, `SessionPRLink`.
- `backend/vcs/webhooks/{github,gitlab,bitbucket}.py` — receivers; each resolves an `Installation` and verifies the delivery against its decrypted `webhook_secret_encrypted`.
- `backend/vcs/webhooks/urls.py` — the only `vcs` routes mounted today (`api/v1/webhooks/{github,gitlab,bitbucket}`).
- `backend/vcs/providers/{github,gitlab,bitbucket}.py` — API clients + collect/extract/convert; `client_for(token, connection_id=)` builds a bearer-token client.
- `backend/vcs/tasks.py` — `collect_pull_requests(repository_id, since)`, `process(payload)`, `sweep_all_installations`, `_client_for_installation`.
- `backend/vcs/scoping.py` — derives the organisation's owned `host/owner` prefixes from `Repository` rows (`_build`, lines ~124-150).
- `backend/connectors/secrets.py` — `encrypt`/`decrypt` (MultiFernet over `settings.CRYPTOGRAPHY_KEYS`).
- `backend/config/settings/base.py:301-307` — GitHub App and GitLab OAuth settings, read and unused.
- `backend/tenants/views.py` / `backend/tenants/urls.py` — the organisation-settings surface; the pattern to copy for admin-gated write views.
- `backend/accounts/permissions.py` — `HasTenantAccess` (404 on foreign tenant), `IsTenantAdmin`, `IsTenantOwner`.
- `web/src/views/OnboardingView.vue` — agent setup tabs; where "Connect your code host" belongs.
- `web/src/views/SettingsView.vue` — data-policy panels; where the installations panel belongs.

The model (`backend/vcs/models.py:12-29`):

```python
class Installation(models.Model):
    """A GitHub App / GitLab / Bitbucket installation on the tenant's org."""

    class Provider(models.TextChoices):
        GITHUB = "github", "GitHub"
        GITLAB = "gitlab", "GitLab"
        BITBUCKET = "bitbucket", "Bitbucket"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="vcs_installations")
    provider = models.CharField(max_length=20, choices=Provider.choices)
    external_id = models.CharField(max_length=100)
    # App installation tokens are short-lived; this holds the refresh material.
    credentials_encrypted = models.BinaryField()
    webhook_secret_encrypted = models.BinaryField()

    class Meta:
        unique_together = [("tenant", "provider", "external_id")]
```

`Repository` (`models.py:32-44`) has `installation = ForeignKey(Installation, null=True, on_delete=SET_NULL)`, `repo_key` (`host/owner/name`), `default_branch`; `unique_together = [("tenant", "repo_key")]`. The only non-test `Repository` creation site is `backend/analytics/management/commands/seed_demo.py:478`.

How the GitHub receiver resolves and verifies (`backend/vcs/webhooks/github.py:67-87`):

```python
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
```

GitLab (`gitlab.py:87-115`) and Bitbucket (`bitbucket.py:89-113`) resolve candidates by `repository__repo_key` (so a `Repository` row must exist before a delivery can even be attributed to an installation), then compare the decrypted per-installation secret.

How collectors authenticate (`backend/vcs/tasks.py:262-279`):

```python
def _client(repository: Repository):
    if repository.installation is None:
        raise ValueError(f"{repository.repo_key} has no installation to collect with")
    return _client_for_installation(repository.installation)


def _client_for_installation(installation: Installation):
    from connectors.secrets import decrypt

    return providers.get(installation.provider).client_for(
        decrypt(installation.credentials_encrypted), connection_id=installation.pk
    )
```

The GitHub client is a plain bearer-token client (`providers/github.py:62-80`):

```python
class GitHubClient:
    def __init__(self, token: str, *, connection_id: int = 0, http: httpx.Client | None = None):
        self.token = token
    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
```

**There is no GitHub App JWT → installation-token exchange anywhere in the
repo.** The settings exist but are never imported (`backend/config/settings/base.py:301-307`):

```python
GITHUB_APP_ID = env("GITHUB_APP_ID", default="")
GITHUB_APP_SLUG = env("GITHUB_APP_SLUG", default="")
GITHUB_APP_PRIVATE_KEY = env("GITHUB_APP_PRIVATE_KEY", default="")
GITHUB_WEBHOOK_SECRET = env("GITHUB_WEBHOOK_SECRET", default="")

GITLAB_OAUTH_CLIENT_ID = env("GITLAB_OAUTH_CLIENT_ID", default="")
GITLAB_OAUTH_CLIENT_SECRET = env("GITLAB_OAUTH_CLIENT_SECRET", default="")
```

The silent drop for an unknown repository (`backend/vcs/tasks.py:126-129`, `:251-253`):

```python
    if payload.endpoint == module.ENDPOINT_PULL_REQUEST:
        repository = _repository_for(payload)
        if repository is None:
            return False
...
def _repository_for(payload):
    _, _, _, pk = _parse_external_id(payload.external_id)
    return Repository.objects.filter(tenant=payload.tenant, repo_key=pk[0]).first()
```

and the sweep that can never reach it (`tasks.py:316-325`) iterates `Repository.objects.values_list("pk")`, not installations.

How the settings surface is built (`backend/tenants/views.py:212-247`, the pattern to copy):

```python
class PolicyView(APIView):
    throttle_scope = "analytics"

    def get_permissions(self):
        if self.request.method == "PATCH":
            return [HasTenantAccess(), CanChangePolicy()]
        return [HasTenantAccess()]

    @extend_schema(responses=DataPolicySerializer)
    def get(self, request, **kwargs):
        return Response(DataPolicySerializer(request.tenant.policy).data)
```

and how admin-gated writes are declared (`backend/onboarding/views.py:177-190`):

```python
class KeyView(OnboardingView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(request=IssueKeyRequestSerializer, responses=IngestKeySerializer)
    def post(self, request, **kwargs):
        raw = keys.issue(request.tenant, request.user)
        return Response(
            {"value": raw, "available": True, "label": keys.label_for(request.user)},
            status=status.HTTP_201_CREATED,
        )
```

Root URLconf mounts per-tenant settings at `api/v1/orgs/<slug:tenant_slug>/settings/` → `tenants.urls` (`backend/config/urls.py:24`). The tenant-isolation sweep (`backend/tests/test_tenant_isolation.py:31-45`) discovers every route whose pattern contains `tenant_slug`, substitutes `x`/`1` for other converters, and asserts a foreign tenant gets 404 — any route you add under the slug is covered automatically.

Tests build installations like this (`backend/tests/test_staging.py:52-70`):

```python
@pytest.fixture(autouse=True)
def crypto(settings):
    settings.CRYPTOGRAPHY_KEYS = [FERNET_KEY]

@pytest.fixture
def installation(tenant):
    return Installation.objects.create(
        tenant=tenant,
        provider=Installation.Provider.GITHUB,
        external_id="99",
        credentials_encrypted=Fernet(FERNET_KEY).encrypt(b"token"),
        webhook_secret_encrypted=Fernet(FERNET_KEY).encrypt(WEBHOOK_SECRET.encode()),
    )
```

Repository conventions to match: module docstrings and comments explain *why*
(see the receiver's oracle comment above); commits use conventional subjects
(`feat(vcs): …`, `fix(otlp): …`); every numeric response field elsewhere is an
envelope, but this surface is configuration, not metrics — plain JSON is
correct here (compare `DataPolicySerializer`). **Never write an AI attribution
trailer** (CLAUDE.md "Attribution of your work"). Money is never involved
here. `docs/repository-scope.md:42-47` states that owners are derived from
`Repository` rows "so connecting a VCS app is all it takes" — this plan is
what makes that sentence true.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up` | postgres, redis, clickhouse healthy |
| Migrations | `make migrate && make ch-migrate` | exit 0 |
| One test file | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/<file> -q` | all pass |
| Backend suite | `make test` | `N passed` |
| Lint/format | `make lint` | `All checks passed!` |
| Migration check | `cd backend && ../.venv/bin/python manage.py makemigrations --check --dry-run` | `No changes detected` |
| Schema | `make schema` then `git diff --stat schema.yaml` | only additive hunks for new paths |
| SPA | `make web-check` | lint, vitest, vue-tsc, vite build all pass |
| Everything | `make check` | exit 0 |

## Scope

**In scope** (the only files you should create or modify):
- `backend/vcs/models.py` (+ one migration under `backend/vcs/migrations/`)
- `backend/vcs/installations.py` (create — service functions)
- `backend/vcs/github_app.py` (create — App JWT + installation token)
- `backend/vcs/views.py` (create), `backend/vcs/urls.py` (create), `backend/vcs/serializers.py` (create)
- `backend/vcs/tasks.py` (BUG-05 fix: warning + installation-driven sweep; repository discovery task)
- `backend/vcs/providers/{github,gitlab,bitbucket}.py` (add `list_repositories`, `register_webhook` where the API supports it)
- `backend/config/urls.py` (mount `vcs.urls` under the slug)
- `backend/config/settings/base.py` (new `BITBUCKET_*`? — no; only read existing settings. Add `GITHUB_APP_INSTALL_URL` derived from `GITHUB_APP_SLUG` if convenient)
- `.env.example` (document `GITHUB_APP_*`, `GITLAB_OAUTH_*` as now *used*)
- `schema.yaml` (regenerated)
- `backend/tests/test_installations_api.py` (create), `backend/tests/test_github_app.py` (create), `backend/tests/test_vcs_tasks_unknown_repo.py` (create)
- `web/src/api/types.ts`, `web/src/api/queries.ts`, `web/src/views/OnboardingView.vue`, `web/src/views/SettingsView.vue`, new `web/src/components/settings/InstallationsPanel.vue` (+ spec), `web/src/router/index.ts` (callback landing route)

**Out of scope** (do NOT touch):
- `backend/vcs/webhooks/*.py` — signature verification is correct; plan 007 owns ordering/replay. Do not change how receivers resolve installations.
- `backend/vcs/matching.py`, `backend/attribution/*` — attribution logic is untouched.
- `backend/vcs/staging.py` — plan 007.
- `backend/tenants/models.py` `DataPolicy` — repo scope policy is separate (`docs/repository-scope.md`).
- Any change to the OTLP or hook ingest paths.

## Git workflow

- Branch: `advisor/020-code-host-onboarding`
- One commit per milestone: `feat(vcs): installations API`, `feat(vcs): GitHub App install flow`, `feat(vcs): GitLab OAuth install flow`, `feat(vcs): Bitbucket installation form`, `feat(vcs): discover repositories and backfill`, `feat(web): connect a code host`, `fix(vcs): retry deliveries for repositories seen later`.
- No AI attribution trailers. Do NOT push or open a PR unless the operator instructed it.

## Steps

### Milestone 1 — Installations API (list / create / delete / repositories / rotate-secret)

#### Step 1.1: Extend the model with what the UI needs

In `backend/vcs/models.py` add to `Installation`:

```python
    # Human-facing label ("acme" org login, GitLab group path, Bitbucket
    # workspace) so an admin can tell two installations apart without decoding
    # an external id.
    display_name = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    # Last successful provider call; NULL until the first discovery runs. The
    # UI reads this to say "connected, never synced" vs "connected".
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
```

Import `from django.conf import settings`. Run `cd backend && ../.venv/bin/python manage.py makemigrations vcs -n installation_metadata`.

**Verify**: `cd backend && ../.venv/bin/python manage.py makemigrations --check --dry-run` → `No changes detected`; `make migrate` → applies one migration.

#### Step 1.2: Service functions in `backend/vcs/installations.py`

Create the module with these functions (all pure Django, no HTTP):

```python
def create_installation(tenant, *, provider, external_id, credentials: str,
                        webhook_secret: str, display_name="", created_by=None) -> Installation
def generate_webhook_secret() -> str          # secrets.token_urlsafe(32)
def rotate_webhook_secret(installation) -> str  # returns the new plaintext once
def remove_installation(installation) -> None   # deletes; Repository.installation -> NULL via SET_NULL
def bind_or_conflict(tenant, provider, external_id) -> Installation | None
```

`bind_or_conflict` must raise a custom `AlreadyBound` exception when an
installation with `(provider, external_id)` exists for a **different** tenant.
The view maps it to HTTP 409 with body `{"detail": "This installation is already connected to another organisation."}` — never naming the other tenant.
Encrypt with `connectors.secrets.encrypt`. Module docstring: why the secret is
generated server-side (a customer-typed secret is reused across products; a
generated one is unique per installation and shown exactly once).

**Verify**: `.venv/bin/ruff check backend/vcs/installations.py` → clean.

#### Step 1.3: Views, serializers, urls

Create `backend/vcs/serializers.py`:

- `InstallationSerializer` (read): `id, provider, external_id, display_name, created_at, last_synced_at, last_error, repository_count`. **Never** any credential or secret field.
- `InstallationCreateSerializer` (write, Bitbucket/GitLab-token form): `provider` (choices), `external_id` (for GitLab: group id or path; for Bitbucket: workspace slug), `credentials` (`CharField(write_only=True)` — a GitLab group/personal access token or a Bitbucket app password `user:password`), `display_name`.
- `WebhookSecretSerializer`: `{"webhook_secret": str}` returned exactly once from create and rotate.
- `RepositorySerializer`: `id, repo_key, default_branch, pull_request_count`.

Create `backend/vcs/views.py`:

- `InstallationListCreateView(APIView)`: `GET` → list for `request.tenant` (permissions `[HasTenantAccess, IsTenantAdmin]`); `POST` → `InstallationCreateSerializer`, calls `bind_or_conflict` then `create_installation` with a generated secret, enqueues `discover_repositories.delay(installation.pk)` (Milestone 5), returns 201 `{installation: ..., webhook_secret: "<plaintext once>", webhook_url: f"{settings.PUBLIC_BASE_URL}/api/v1/webhooks/{provider}"}`. `throttle_scope = "settings_write"`.
- `InstallationDetailView`: `DELETE` → `remove_installation`; 404 for another tenant's id (filter by `tenant=request.tenant`, never `get(pk=)`).
- `InstallationRepositoriesView`: `GET .../installations/<int:installation_id>/repositories`.
- `RotateWebhookSecretView`: `POST .../installations/<int:installation_id>/rotate-secret` → 200 `WebhookSecretSerializer`. Docstring: rotation is the answer to "our secret leaked"; the old secret stops verifying immediately (SEC-12).

All views: `permission_classes = [HasTenantAccess, IsTenantAdmin]`, `@extend_schema` with the serializers (drf-spectacular; mirror `tenants/views.py`).

Create `backend/vcs/urls.py`:

```python
urlpatterns = [
    path("installations", views.InstallationListCreateView.as_view(), name="installations"),
    path("installations/<int:installation_id>", views.InstallationDetailView.as_view(), name="installation-detail"),
    path("installations/<int:installation_id>/repositories", views.InstallationRepositoriesView.as_view(), name="installation-repositories"),
    path("installations/<int:installation_id>/rotate-secret", views.RotateWebhookSecretView.as_view(), name="installation-rotate-secret"),
]
```

Mount in `backend/config/urls.py` after the `tenants.urls` line:

```python
    path("api/v1/orgs/<slug:tenant_slug>/settings/", include("vcs.urls")),
```

**Verify**: `DATABASE_URL=… .venv/bin/pytest backend/tests/test_tenant_isolation.py -q` → all pass **and** the parametrised ids now include `installations`, `installation-detail`, `installation-repositories`, `installation-rotate-secret` (run with `-v | grep installation` to confirm the sweep discovered them).

#### Step 1.4: Tests — `backend/tests/test_installations_api.py`

Model after `backend/tests/test_onboarding.py` (fixtures `make_tenant`, `make_user`, `make_member`, `client.force_login`; see how `as_member` is built there) and `test_staging.py` for the `crypto` autouse fixture. Cases:

1. `test_admin_creates_a_gitlab_installation_and_sees_the_secret_once` — POST returns 201 with `webhook_secret` and `webhook_url`; GET list returns the row with **no** `webhook_secret`/`credentials` keys.
2. `test_a_plain_member_cannot_create_or_list_installations` — 403 (member of the tenant; `IsTenantAdmin` denies).
3. `test_an_installation_bound_to_another_tenant_is_refused_with_409` — create for tenant A, POST same `(provider, external_id)` as tenant B admin → 409; body does not contain tenant A's slug or name.
4. `test_rotate_secret_invalidates_the_old_one` — build a GitLab installation + repository (copy the fixture shape), rotate, then POST a webhook to `/api/v1/webhooks/gitlab` with the **old** token → 401; with the new token → 202. (Reuse the payload builder from `test_gitlab_provider.py`.)
5. `test_delete_keeps_repositories_but_unlinks_them` — after DELETE, `Repository.objects.get(pk=…).installation is None` and pull requests still exist.
6. `test_credentials_are_stored_encrypted` — after create, `installation.credentials_encrypted` does not contain the plaintext bytes and `decrypt(...)` returns it.

**Verify**: the file passes; `make lint` clean.

### Milestone 2 — GitHub App install flow

#### Step 2.1: App JWT and installation tokens — `backend/vcs/github_app.py`

GitHub Apps authenticate with an RS256 JWT signed by the App private key, then
exchange it for a 1-hour installation token via
`POST https://api.github.com/app/installations/{installation_id}/access_tokens`.
Do **not** add PyJWT: `cryptography` is already a runtime dependency (Fernet),
and an RS256 JWT is base64url(header).base64url(claims).base64url(signature).
Implement:

```python
def app_jwt(now: int | None = None) -> str
    # header {"alg":"RS256","typ":"JWT"}, claims {"iat": now-60, "exp": now+540, "iss": settings.GITHUB_APP_ID}
    # sign with serialization.load_pem_private_key(settings.GITHUB_APP_PRIVATE_KEY.encode(), None)
    #   .sign(signing_input, padding.PKCS1v15(), hashes.SHA256())

def installation_token(installation_id: str, *, http: httpx.Client | None = None) -> tuple[str, datetime]
    # POST /app/installations/{id}/access_tokens with Authorization: Bearer <app_jwt>
    # returns (token, expires_at); raise GitHubAppNotConfigured if GITHUB_APP_ID/PRIVATE_KEY empty

def client_for_installation(installation) -> GitHubClient
    # cache token in django cache key f"gh_inst_token:{installation.pk}" for expires_at - 5 min
```

`settings.GITHUB_APP_PRIVATE_KEY` may arrive with literal `\n` sequences from
an env file — normalise with `.replace("\\n", "\n")` before parsing, and say
why in a comment.

Then change `backend/vcs/tasks.py::_client_for_installation` so that for
`Installation.Provider.GITHUB` it calls `github_app.client_for_installation(installation)`
**when `settings.GITHUB_APP_ID` is set**, and otherwise falls back to the
stored token (which keeps the existing tests, which encrypt `b"token"`,
green). Document: for a GitHub App the per-installation `credentials_encrypted`
holds nothing secret (store the string `app`); the private key is app-global
and lives in settings only (this matches the `.env.example` comment "never in a
per-installation database row").

**Verify**: new `backend/tests/test_github_app.py`: (a) `app_jwt()` with a
freshly generated RSA key (`cryptography.hazmat.primitives.asymmetric.rsa.generate_private_key`)
verifies with the public key and has `iss == settings.GITHUB_APP_ID`; (b)
`installation_token` against an `httpx.MockTransport` returning
`{"token": "ghs_x", "expires_at": "..."}` returns the token and caches it; (c)
`GitHubAppNotConfigured` raised when settings are empty. All pass.

#### Step 2.2: Start + callback endpoints

Add to `backend/vcs/views.py` and `urls.py`:

- `GET .../settings/installations/github/start` (admin): mints `state = signing.dumps({"t": tenant.pk, "u": user.pk}, salt="vcs.github.install")` and responds `{"url": f"https://github.com/apps/{settings.GITHUB_APP_SLUG}/installations/new?state={state}"}` (the SPA opens it; do not redirect from an XHR). 503 with `{"detail": "GitHub App is not configured on this server."}` when `GITHUB_APP_SLUG` is empty.
- `GET /api/v1/vcs/github/callback?installation_id=&setup_action=&state=` — **not** under the tenant slug (GitHub calls it; mount in `config/urls.py` as `path("api/v1/vcs/", include("vcs.callback_urls"))`). Permission: authenticated session user only (`IsAuthenticated`). Steps: `signing.loads(state, salt=..., max_age=600)` → `BadSignature`/`SignatureExpired` → 400; load tenant by pk and require the **calling user** to be an admin member of it (compare `request.user.pk == u` and `Membership.role in (OWNER, ADMIN)`), else 404; `bind_or_conflict` → 409; fetch installation metadata with `installation_token` (`GET /app/installations/{id}` using the app JWT for `account.login`) → `display_name`; `create_installation(..., credentials="app", webhook_secret=settings.GITHUB_WEBHOOK_SECRET)` — a GitHub App has **one** webhook secret configured on the App, so the per-installation encrypted copy is that value (keeps the receiver unchanged); enqueue `discover_repositories`; redirect (302) to `f"{settings.PUBLIC_BASE_URL}/settings?org={tenant.slug}&connected=github"`.

Because the callback is mounted outside the slug, add it explicitly to
`backend/tests/test_installations_api.py`:

7. `test_github_callback_rejects_tampered_or_expired_state` — modified state → 400; `freezegun`-free approach: sign with `signing.dumps` then call `signing.loads(max_age=-1)` in the test to prove expiry is enforced, or monkeypatch `time.time`.
8. `test_github_callback_binds_only_to_the_tenant_in_state_and_only_for_its_admin` — user is admin of A, state says tenant B → 404; anonymous → 401/302 to login, never 500.
9. `test_github_callback_creates_the_installation_and_queues_discovery` — `httpx.MockTransport` for the metadata call; `discover_repositories.delay` monkeypatched to record the pk.

**Verify**: file passes; `make lint`.

### Milestone 3 — GitLab OAuth

- `GET .../installations/gitlab/start` → `{"url": "https://gitlab.com/oauth/authorize?client_id=…&redirect_uri={PUBLIC_BASE_URL}/api/v1/vcs/gitlab/callback&response_type=code&scope=read_api&state=…"}` using `GITLAB_OAUTH_CLIENT_ID` (503 when empty). Support self-managed via an optional `?base_url=` stored in `Installation.credentials` JSON (`{"base_url": ..., "access_token": ..., "refresh_token": ..., "expires_at": ...}` encrypted as one string).
- `GET /api/v1/vcs/gitlab/callback?code=&state=` → exchange at `{base_url}/oauth/token` (`grant_type=authorization_code`, client id/secret, redirect_uri) with `httpx`; store tokens encrypted; `external_id` = the token's user id from `GET /api/v4/user` (or the chosen group id — ask the user to pick a group in the SPA in Milestone 6; until then use the user id); enqueue discovery; redirect as in 2.2.
- Extend `providers/gitlab.py::client_for` to accept a `base_url` (it already computes `API_ROOT`-style URLs — find where and thread it through); token refresh: in `_client_for_installation`, if `expires_at` is within 5 minutes, refresh via `grant_type=refresh_token` and re-save.
- Webhook registration: `POST /api/v4/projects/{id}/hooks` with `url={PUBLIC_BASE_URL}/api/v1/webhooks/gitlab`, `token=<generated secret>`, `merge_requests_events=true` per discovered project (Milestone 5 calls this per repository).

Tests (same file): callback state tests as for GitHub; token exchange mocked with `httpx.MockTransport`; refresh path mocked.

**Verify**: tests pass.

### Milestone 4 — Bitbucket

Bitbucket Cloud has no install flow that fits; the form is the flow. `POST installations` with `provider=bitbucket`, `external_id=<workspace slug>`, `credentials="<username>:<app password>"`. Validate by calling `GET https://api.bitbucket.org/2.0/workspaces/{slug}` through `providers.bitbucket.client_for` before saving (a bad credential is refused at entry with 400 `{"detail": "Bitbucket rejected these credentials."}`, not surfaced hours later). Webhook registration: `POST /2.0/repositories/{workspace}/{repo}/hooks` with `events=["pullrequest:created","pullrequest:updated","pullrequest:fulfilled","pullrequest:rejected"]`, `secret=<generated>` (Bitbucket supports a hook secret since 2023; if the API rejects `secret`, STOP — see STOP conditions).

Test: create with mocked probe 200 → 201; mocked probe 401 → 400 and no row.

### Milestone 5 — Repository discovery and backfill

#### Step 5.1: `list_repositories` per provider

Add to each `providers/*.py` a generator `list_repositories(client, external_id) -> Iterator[tuple[repo_key, default_branch, provider_repo_id]]`:
- GitHub: `GET /installation/repositories` (installation token), `html_url` → `normalize_repo_key` (import from `vcs.matching` exactly as the receivers do).
- GitLab: `GET /api/v4/projects?membership=true&min_access_level=30&per_page=100` (or `/groups/{id}/projects` when a group was chosen), `web_url`.
- Bitbucket: `GET /2.0/repositories/{workspace}?pagelen=100`, `links.html.href`.

#### Step 5.2: `discover_repositories` task

In `backend/vcs/tasks.py`:

```python
@shared_task(name="vcs.tasks.discover_repositories")
def discover_repositories(installation_id: int) -> int:
    """Create Repository rows for everything the installation can see, register
    webhooks where the provider needs them (GitLab, Bitbucket), then backfill."""
```

For each discovered repo: `Repository.objects.update_or_create(tenant=…, repo_key=…, defaults={"installation": installation, "default_branch": …})`; register the webhook for GitLab/Bitbucket (idempotent: list hooks first, skip if our URL is present); then `collect_pull_requests.delay(repository.pk, since=(now - 90d).isoformat())`; set `last_synced_at`; on exception set `last_error` and re-raise. `scoping.invalidate(tenant.pk)` at the end so the ingest scope picks up the new owners (`backend/vcs/scoping.py` exposes `invalidate` — confirm the name; `tenants/views.py:243` calls `scoping.invalidate(request.tenant.pk)`).

#### Step 5.3: BUG-05 — never drop a delivery for a repository we have not seen yet

In `process()` (`tasks.py:126-129`) replace the silent `return False` with:

```python
        if repository is None:
            logger.warning(
                "No repository %s for tenant %s; delivery %s kept in staging for the next sweep",
                _parse_external_id(payload.external_id)[3][0], tenant.pk, payload.pk,
            )
            return False
```

and add `@shared_task(name="vcs.tasks.sweep_installations")` that walks
`Installation.objects.all()` and calls `discover_repositories.delay(pk)`;
schedule it daily in `backend/config/celery.py` next to `sweep_all_installations`
(read the existing `beat_schedule` entries and copy their shape). Then
`replay_unprocessed_payloads`: after discovery, re-`process()` staged
`RawPayload` rows for the tenant whose repository now exists (query
`RawPayload.objects.filter(tenant=…, endpoint=module.ENDPOINT_PULL_REQUEST)` for
external ids whose repo_key now matches — reuse `_parse_external_id`).

Test `backend/tests/test_vcs_tasks_unknown_repo.py`: stage a GitHub PR payload for a repo with no `Repository` row → `process()` returns False and logs a warning (`caplog`); create the repository; run the replay → `PullRequest` exists.

**Verify**: both new test files pass; `make test` green.

### Milestone 6 — SPA

- `web/src/api/types.ts`: `Installation`, `InstallationListResponse`, `InstallationCreateRequest`, `InstallationCreated` (`installation`, `webhook_secret`, `webhook_url`), `InstallStartResponse` (`url`).
- `web/src/api/queries.ts`: `useInstallations(slug)`, `useCreateInstallation(slug)`, `useDeleteInstallation(slug)`, `useRotateWebhookSecret(slug)`, `useInstallStart(slug, provider)` — follow `useRotateKey`/`useUpdateDataPolicy` (`queries.ts:305-335`) for the mutation shape and `orgPath(slug, 'settings/installations')`.
- `web/src/components/settings/InstallationsPanel.vue`: table of installations (provider, display name, repositories, last synced, error), a "Connect GitHub" button (calls start, `window.open(url)`), "Connect GitLab" (same), a Bitbucket form (workspace, username, app password — `type="password"`), per-row "Rotate secret" and "Remove" (with a confirm; no browser `confirm()` — use the existing modal pattern if one exists, else an inline two-step button). After create/rotate, show the secret once in a `SnippetBlock`-style copyable block with the webhook URL and the sentence "Shown once. Paste it into the webhook's secret field." (For GitHub the secret is app-global, so hide the block and say the App's webhook is already configured.)
- Mount the panel on `SettingsView.vue` above "Reconciliation" and add a "Connect your code host" `AppPanel` at the top of `OnboardingView.vue` that links to Settings when no installation exists (use `useInstallations`; empty → prompt; non-empty → "N repositories connected").
- Router: no new page needed; the callback redirects to `/settings?org=…&connected=github` — read `connected` in `SettingsView.vue` to show a success `StateBlock` once and strip the param (see `useQueryParam` in `web/src/lib/urlState.ts`).
- Spec `InstallationsPanel.spec.ts` following `web/src/components/ContextMeter.spec.ts`: renders rows; empty state; secret block appears after a mocked create.

**Verify**: `make web-check` passes.

### Milestone 7 — Documentation touch

Update `.env.example` comments for `GITHUB_APP_*` and `GITLAB_OAUTH_*` to say
which endpoints use them and the callback URLs to register on the provider
(`{PUBLIC_BASE_URL}/api/v1/vcs/github/callback`, `/api/v1/vcs/gitlab/callback`,
webhook `{PUBLIC_BASE_URL}/api/v1/webhooks/<provider>`). Plan 022 owns the
broader `.env.example` rewrite; keep this to the six lines.

**Verify**: `make check` → exit 0; `make schema` → `git diff --stat schema.yaml` shows only the new `installations`/`vcs` paths.

## Test plan

- New: `backend/tests/test_installations_api.py` (cases 1–9 above), `backend/tests/test_github_app.py` (a–c), `backend/tests/test_vcs_tasks_unknown_repo.py` (2 cases), `web/src/components/settings/InstallationsPanel.spec.ts`.
- Structural patterns: `backend/tests/test_onboarding.py` (auth + client), `backend/tests/test_staging.py` (installation/repository fixtures, `crypto` autouse), `backend/tests/test_litellm.py` (`httpx.MockTransport` recorder pattern).
- Existing suites that must stay green unchanged: `test_staging.py`, `test_gitlab_provider.py`, `test_bitbucket_provider.py`, `test_tenant_isolation.py`, `test_role_sweep.py`.
- Verification: `make test` → all pass including ≥14 new tests; `make web-check` → passes with the new spec.

## Done criteria

- [ ] `make check` exits 0
- [ ] `cd backend && ../.venv/bin/python manage.py makemigrations --check --dry-run` → `No changes detected`
- [ ] `grep -rn "Installation.objects.create" backend --include='*.py' | grep -v /tests/` returns `backend/vcs/installations.py` only
- [ ] `grep -n "GITLAB_OAUTH_CLIENT_ID\|GITHUB_APP_PRIVATE_KEY" backend --include='*.py' -r | grep -v settings/` returns at least one non-settings use each
- [ ] `test_tenant_isolation.py -v` lists the four `installation*` routes
- [ ] `schema.yaml` diff is additive only
- [ ] A manual run: with a real GitHub App configured in `.env`, "Connect GitHub" in the SPA round-trips to an `Installation` row and repositories appear on `/repositories` within one `discover_repositories` run (record the outcome in the PR)
- [ ] No files outside the in-scope list are modified (`git status`)
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back (do not improvise) if:

- The excerpts under "Current state" do not match the live code (drift).
- `providers/github.py::client_for` or the GitHub client no longer takes a bearer token string — the token-minting design in Milestone 2 assumes it.
- Bitbucket's hook API rejects a `secret` field (older Cloud API): report it; do not fall back to an unsigned hook — the receiver requires a signature.
- You need to change how any receiver in `backend/vcs/webhooks/` resolves an installation (e.g. GitLab needs the installation before the repository exists) — report the design gap; a possible answer is resolving GitLab/Bitbucket installations by `external_id` from the payload's namespace/workspace, but that is a receiver change owned by plan 007's neighbourhood.
- The tenant-isolation sweep fails for a new route for any reason other than a missing `HasTenantAccess`.
- A provider API call is needed during a request cycle that takes > 2 s (e.g. metadata fetch in the callback): move it to the discovery task instead of adding retries inline.

## Maintenance notes

- Plan 005 (webhook ordering/replay) and this plan both touch the delivery path; land 005 first or in the same release — real deliveries start arriving only after this plan.
- SEC-12 (key rotation) is partially addressed by `rotate-secret`; encryption-key rotation for `credentials_encrypted` remains a separate plan.
- Reviewers should scrutinise: the `state` salt/max_age, that the callback compares `request.user.pk` to the state's user **and** checks admin membership, the 409 body never names the other tenant, and that no serializer ever emits `credentials_encrypted`/`webhook_secret_encrypted`.
- When GitHub Enterprise Server support is added, `API_ROOT` in `providers/github.py` and the App URL in `start` need a per-installation base URL — the GitLab `base_url` shape is the template.
- Deferred: choosing a GitLab group in the SPA (uses user-scoped token until then); per-repository enable/disable toggles; Bitbucket Server.
