# Plan 005: Only the product's own login and signup are reachable; allauth serves social callbacks alone

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/config/urls.py backend/config/settings/base.py backend/accounts/views.py backend/tests/test_smoke_deploy.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P2
- **Effort**: S
- **Risk**: MED (social login callbacks must keep working; the SPA's Google/Microsoft buttons depend on them)
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`backend/config/urls.py:36` mounts `allauth.urls` wholesale. With
`ACCOUNT_LOGIN_METHODS = {"email"}` and `ACCOUNT_SIGNUP_FIELDS` set, allauth's
server-rendered `/accounts/login/` and `/accounts/signup/` are live, and nginx
proxies `/accounts/` to Django in production. Those two views know nothing
about the product's rules: `accounts.views.LoginView` refuses password login
for a tenant whose realm requires SSO ("the control an enterprise security
review asks for by name"), and `SignupView` provisions a tenant and an owner
membership. allauth's signup creates a bare `User` with no membership; allauth's
login skips the realm check entirely. The tenant-isolation sweep only covers
routes containing `tenant_slug`, so nothing in the suite would notice.

What allauth is actually needed for is the social-login round trip (Google,
Microsoft): `/accounts/<provider>/login/` and `/accounts/<provider>/login/callback/`,
plus its `AccountMiddleware` and auth backend. After this plan those remain
and the password login/signup/password-reset HTML views are not routed at
all — a route-inventory test pins the list so an allauth upgrade cannot
silently re-add them.

## Current state

- `backend/config/urls.py:36` — `path("accounts/", include("allauth.urls")),`
- `backend/config/settings/base.py:45-49` — installed apps include
  `allauth`, `allauth.account`, `allauth.socialaccount`, and the google and
  microsoft providers; `:119` — `allauth.account.middleware.AccountMiddleware`;
  `:183` — `allauth.account.auth_backends.AuthenticationBackend`;
  `:186-188`:

```python
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
```

  `:196-197` — `SOCIALACCOUNT_EMAIL_AUTHENTICATION = True`,
  `SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True`. No
  `ACCOUNT_ADAPTER` or `SOCIALACCOUNT_ADAPTER` is configured (grep returns none).
- `backend/accounts/urls.py` — the product's JSON auth: `realm`, `login`,
  `logout`, `signup`, `verify-email` under `/api/v1/auth/`.
- `backend/accounts/views.py:83-113` — `LoginView` does
  `auth_registry.resolve_realm(email)` and returns 403 when the realm is SSO
  without password. `:169-240` — `SignupView` provisions the tenant.
- `backend/accounts/auth_registry.py:53-` — `resolve_realm`.
- allauth's own URLconf (installed 65.x): `allauth/urls.py:33` includes
  `allauth.account.urls` at the root of the mount, `:38` includes
  `allauth.socialaccount.urls` under `3rdparty/`, and lines 42-58 add each
  provider's patterns (`<slug>/login/`, `<slug>/login/callback/`, from
  `allauth/socialaccount/providers/oauth2/urls.py:8-17`). `allauth/account/urls.py:11-19`
  defines `account_login` at `login/`, `account_signup` at `signup/`, plus
  email/password-reset/reauthenticate views.
- `web/src/views/LoginView.vue:50` — comment: "django-allauth is mounted at
  /accounts/, outside the JSON API." Read the surrounding code to see which
  `/accounts/...` URLs the SPA actually navigates to for social login (Step 1).
- `backend/tests/test_smoke_deploy.py:131-166` — `test_every_url_in_the_root_conf_resolves`
  walks the root resolver, and `PUBLIC_ROUTES` + `test_public_route_keeps_its_url`
  pin named routes. This is the pattern for the new inventory test.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Route dump | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 .venv/bin/python backend/manage.py show_urls 2>/dev/null \|\| .venv/bin/python - <<'EOF'`<br>`import django, os; os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings.test"); import sys; sys.path.insert(0,"backend"); django.setup()`<br>`from django.urls import get_resolver`<br>`def walk(p, prefix=""):`<br>`    for u in p.url_patterns:`<br>`        if hasattr(u, "url_patterns"): walk(u, prefix + str(u.pattern))`<br>`        else: print(prefix + str(u.pattern), getattr(u, "name", ""))`<br>`walk(get_resolver())`<br>`EOF` | prints every route; before the change it lists `accounts/login/` and `accounts/signup/` |
| Tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_smoke_deploy.py backend/tests/test_auth_login.py backend/tests/test_signup.py -q` | all pass |
| Full gate | `make lint && make test` | exit 0 |

(`show_urls` needs django-extensions, which is not installed; use the inline script.)

## Scope

**In scope**:
- `backend/config/urls.py`
- `backend/tests/test_smoke_deploy.py` (add the inventory test) — or a new `backend/tests/test_auth_surface.py` if the smoke file is the wrong home
- `backend/config/settings/base.py` only if Step 2 chooses the adapter approach

**Out of scope**:
- `backend/accounts/views.py`, `auth_registry.py` — the product views are correct.
- `web/` — the SPA's social-login URLs must keep working unchanged; if they don't, STOP.
- `ACCOUNT_EMAIL_VERIFICATION`, `SOCIALACCOUNT_*` settings — the email-verification flow for the product's own signup uses `accounts.verification`; do not touch.
- MFA/`allauth.mfa` — a separate finding.

## Git workflow

- Branch: `advisor/005-scope-allauth-routes`
- One commit: `fix(auth): route only the social-login half of allauth`
- No attribution trailers. Do NOT push unless instructed.

## Steps

### Step 1: Inventory what the SPA and tests use under `/accounts/` (read-only)

- `grep -rn "/accounts/" web/src backend --include='*.vue' --include='*.ts' --include='*.py' | grep -v node_modules` → list every path. Expected: provider login URLs of the form `/accounts/google/login/` and `/accounts/microsoft/login/` (or built via a helper), plus test references.
- Run the route dump (commands table) and save it to `/tmp/routes-before.txt`.

**Verify**: you have both lists; note any `/accounts/` path that is not a provider `login/` or `login/callback/` — that is a consumer this plan must keep (e.g. password reset) and goes into Step 2's include list.

### Step 2: Replace the wholesale include

In `backend/config/urls.py` replace line 36 with an explicit list built from
allauth's provider patterns, so `account_login`/`account_signup` are never
routed:

```python
    # Only the social-login round trip is served by allauth. Its HTML password
    # login and signup views would bypass accounts.views.LoginView's realm
    # check (SSO-required tenants) and SignupView's tenant provisioning, so
    # they are not mounted; the JSON API under /api/v1/auth is the only front
    # door. A route-inventory test pins this list against allauth upgrades.
    path("accounts/", include("allauth.socialaccount.providers.google.urls")),
    path("accounts/", include("allauth.socialaccount.providers.microsoft.urls")),
```

Check each provider's `urls.py` exports `urlpatterns` (google's does:
`.venv/lib/python3.*/site-packages/allauth/socialaccount/providers/google/urls.py`;
confirm microsoft's the same way). If a provider module lacks `urlpatterns`,
build them with `default_urlpatterns(<ProviderClass>)` from
`allauth.socialaccount.providers.oauth2.urls` instead.

If Step 1 found a consumer of password reset (`account_reset_password`),
add exactly that pattern from `allauth.account.urls` by name rather than the
whole include — or STOP if it is the SPA's forgot-password flow and there is
no product replacement.

Alternative if the include approach breaks allauth internals (reverse lookups
of `account_login` from its own middleware/templates during the social flow —
seen as `NoReverseMatch` in Step 4): keep the wholesale include but install an
adapter. Create `backend/accounts/allauth_adapter.py` with
`class AccountAdapter(DefaultAccountAdapter)` overriding
`is_open_for_signup(request) -> False` and `pre_login(...)`/`login` to reject
non-social password logins (raise `ImmediateHttpResponse(HttpResponseForbidden())`
when `request.path` starts with `/accounts/login`), set
`ACCOUNT_ADAPTER = "accounts.allauth_adapter.AccountAdapter"`, and make the
inventory test assert `GET /accounts/login/` and `POST /accounts/signup/`
return 403/404 instead of "not routed". Prefer the include approach; use the
adapter only on the STOP-condition evidence.

**Verify**: route dump → `accounts/login/` and `accounts/signup/` absent;
`accounts/google/login/callback/` and `accounts/microsoft/login/callback/`
present. `diff /tmp/routes-before.txt <(route dump)` → only allauth account
routes removed.

### Step 3: Pin the surface

Append to `backend/tests/test_smoke_deploy.py` (next to `PUBLIC_ROUTES`):

```python
# allauth is mounted for the social-login round trip only. Its own password
# login/signup views would sidestep the product's realm check and tenant
# provisioning, so they must not resolve -- an allauth upgrade that re-adds
# them through a wider include shows up here, not in a security review.
UNROUTED = ["/accounts/login/", "/accounts/signup/", "/accounts/password/reset/"]
SOCIAL = ["/accounts/google/login/callback/", "/accounts/microsoft/login/callback/"]


@pytest.mark.parametrize("url", UNROUTED)
def test_allauths_password_views_are_not_routed(url):
    with pytest.raises(Resolver404):
        resolve(url)


@pytest.mark.parametrize("url", SOCIAL)
def test_the_social_login_callbacks_stay_routed(url):
    assert resolve(url).url_name.endswith("_callback")
```

(If Step 1 kept password reset, drop it from `UNROUTED` and add it to a
`KEPT` list with a resolve assertion.)

Also add a request-level check in `backend/tests/test_auth_login.py` (read
its fixtures first): `client.get("/accounts/login/")` → 404, and
`client.post("/api/v1/auth/login", ...)` still behaves as its existing tests
assert (no change).

**Verify**: test command → all pass, including the new parametrised tests.

### Step 4: Exercise the social flow's URL reversing

allauth's social views reverse names during the flow (`socialaccount_login_cancelled`,
`socialaccount_signup`, `account_login` on some error paths). Run the full
auth test files and grep the suite for social-login tests:
`grep -rln "socialaccount\|google" backend/tests`. Run them. If any raise
`NoReverseMatch`, add the specific named pattern from `allauth.socialaccount.urls`
(`3rdparty/…`) it needs — the `login/cancelled/`, `login/error/` and
`signup/` social views are legitimate to keep under `/accounts/3rdparty/`
(`path("accounts/3rdparty/", include("allauth.socialaccount.urls"))`) since
they do not create password accounts; note `socialaccount_signup` **does**
create a user for a new social identity — confirm with the product owner
whether an unknown Google user should be able to self-provision; if not, keep
`socialaccount_signup` out and let `SOCIALACCOUNT_AUTO_SIGNUP`/adapter policy
apply (STOP and report if unclear).

**Verify**: `make test` → all pass.

### Step 5: Gate

**Verify**: `make lint` → `All checks passed!`; `make test` → all pass.

## Test plan

- `test_smoke_deploy.py`: `test_allauths_password_views_are_not_routed` (3 urls), `test_the_social_login_callbacks_stay_routed` (2 urls) — modelled on `test_public_route_keeps_its_url`.
- `test_auth_login.py`: a 404 on `GET /accounts/login/`; existing product login tests unchanged.
- Existing: every test in `backend/tests/test_auth_login.py`, `test_signup.py`, `test_role_sweep.py` keeps passing.

## Done criteria

- [ ] Route dump shows no `accounts/login/` or `accounts/signup/`
- [ ] Route dump shows both provider `login/callback/` routes
- [ ] New tests exist and pass; `make test` exits 0; `make lint` exits 0
- [ ] `grep -n 'include("allauth.urls")' backend/config/urls.py` → no match (include approach) — or `ACCOUNT_ADAPTER` set and the 403/404 tests pass (adapter approach)
- [ ] `git status` shows only in-scope files
- [ ] `plans/README.md` status row updated

## STOP conditions

- The SPA navigates to an `/accounts/` URL other than a provider `login/`
  path (Step 1) and no product replacement exists.
- Social login tests raise `NoReverseMatch` for `account_login`/`account_signup`
  even after Step 4's `3rdparty/` include — allauth's flow requires the
  password views to exist by name; switch to the adapter approach and report.
- The question in Step 4 about self-provisioning of unknown social users has
  no answer in the codebase (grep `SOCIALACCOUNT_AUTO_SIGNUP`, `is_open_for_signup`) — report rather than decide.

## Maintenance notes

- Adding a third social provider means adding its `urls` include here; the
  inventory test will not catch a missing provider, only a re-added password
  view — consider adding each provider's callback to `SOCIAL`.
- Reviewer: check the `/accounts/` nginx location (`web/nginx.conf:57-63`)
  still proxies — it should; nothing changes on the edge.
- Deferred: `allauth.mfa` (TOTP) and per-account login lockout are a separate
  finding (SEC-11); when MFA lands it will need `2fa/` routes added here on
  purpose.
