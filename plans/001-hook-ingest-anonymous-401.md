# Plan 001: An unauthenticated POST to the hook ingest endpoint is answered 401, never 500

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/ingest/views.py backend/tests/test_ingest_surface_isolation.py backend/tests/test_hook_endpoint_contract.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`POST /api/v1/ingest/session-context` is where the laptop hook uploads git
context. Its authenticator returns `None` (meaning "I have no opinion") when
the `Authorization` header is missing or not `Bearer`, and the view sets
`permission_classes = []`, overriding the project-wide `IsAuthenticated`
default. An anonymous request therefore reaches `post()`, where
`request.tenant_id` is read on a request that never had it set — an
`AttributeError`, surfaced as a 500.

Two things are wrong with that. CLAUDE.md invariant 13 says a 500 on an ingest
surface is the one status the fleet must never see (the exporter and the hook
treat it as "server broken", not "I am unauthenticated"). And the sibling OTLP
receiver deliberately answers 401 with `WWW-Authenticate` for the same
condition; the two endpoints accept the same credential and must not be
distinguishable, or a caller can probe which one has looser handling. After
this plan, a missing, malformed, unknown or revoked key all produce the same
401 on both surfaces.

## Current state

- `backend/ingest/views.py` — the hook ingest endpoint (authenticator, throttle,
  serializer, `SessionContextView`).
- `backend/otlp/views.py` — the OTLP receiver; the 401 shape to mirror.
- `backend/tests/test_ingest_surface_isolation.py` — bearer-key sweep for both
  ingest surfaces; the test file to extend.
- `backend/tests/test_hook_endpoint_contract.py` — asserts the view's
  authenticator list; unchanged, but read it for context.

The authenticator, `backend/ingest/views.py:40-58`:

```python
    def authenticate(self, request):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return None

        raw = header.removeprefix("Bearer ").strip()
        tenant_id = ingest_keys.resolve(raw)
        if tenant_id is None:
            raise AuthenticationFailed("Invalid ingest key")

        request.tenant_id = tenant_id
        ...
        return (IngestPrincipal(tenant_id), ingest_keys.fingerprint(raw))

    def authenticate_header(self, request):
        # DRF would otherwise answer AuthenticationFailed with a bare 403. ...
        return 'Bearer realm="ingest"'
```

The view, `backend/ingest/views.py:148-151`:

```python
class SessionContextView(APIView):
    authentication_classes = [IngestKeyAuthentication]
    permission_classes = []
    throttle_classes = [IngestThrottle]
```

The unguarded reads inside `post()`: `backend/ingest/views.py:176`
(`self._apply(request.tenant_id, serializer)`, inside a `try/except Exception`
that swallows the error per record) and `:198`
(`scoping.client_policy(request.tenant_id)`, outside any handler — this is the
500).

The project default that the empty list overrides,
`backend/config/settings/base.py:229-235`:

```python
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [...],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
```

The OTLP receiver's answer for the same condition, `backend/otlp/views.py:43-46`
and `:118-124`:

```python
def _unauthorized() -> HttpResponse:
    response = HttpResponse(status=401)
    response["WWW-Authenticate"] = 'Bearer realm="otlp"'
    return response
...
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return _unauthorized()
```

Existing test pattern, `backend/tests/test_ingest_surface_isolation.py:30-38,115-124`:

```python
INGEST_URL = "/api/v1/ingest/session-context"

@pytest.fixture
def key_for(make_tenant):
    def _make(slug: str) -> str:
        return IngestKey.issue(make_tenant(slug), "laptops")[1]
    return _make
...
def test_unknown_key_is_rejected_identically_to_a_missing_one(key_for, client):
    good = key_for("acme")
    response = client.post(
        INGEST_URL, data={"records": []}, content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {good[:-4]}xxxx",
    )
    assert response.status_code == 401
```

Conventions: tests are named as sentences; comments explain *why*; DRF's
`IsAuthenticated` checks `request.user.is_authenticated`, and
`IngestPrincipal` (from `common/principals.py`) is what the authenticator
returns as `request.user` — confirm it reports `is_authenticated = True`
before relying on the permission class (Step 1).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up` | postgres/redis/clickhouse healthy |
| Tests (targeted) | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_ingest_surface_isolation.py backend/tests/test_hook_endpoint_contract.py -q` | all pass |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` |

## Scope

**In scope** (the only files you should modify):
- `backend/ingest/views.py`
- `backend/tests/test_ingest_surface_isolation.py`

**Out of scope** (do NOT touch):
- `backend/otlp/views.py` — already correct; the point is to match it.
- `common/ingest_keys.py`, `common/principals.py` — shared lookup; a change
  here is a different plan.
- `agent/hooks/cc_context.py` — the client; it already sends `Bearer`.

## Git workflow

- Branch: `advisor/001-hook-ingest-anonymous-401`
- One commit, subject `fix(ingest): answer an anonymous hook upload with 401, not 500`
- No attribution trailers of any kind (CLAUDE.md forbids crediting agents).
- Do NOT push or open a PR unless the operator instructed it.

## Steps

### Step 1: Confirm `IngestPrincipal` satisfies `IsAuthenticated`

Read `backend/common/principals.py`. `IsAuthenticated` returns
`bool(request.user and request.user.is_authenticated)`. If `IngestPrincipal`
has `is_authenticated = True`, use the permission class (Step 2a). If it does
not, use the authenticator fix (Step 2b) instead — do not add attributes to
`IngestPrincipal` (out of scope).

**Verify**: `grep -n "is_authenticated" backend/common/principals.py` → one
line reading `is_authenticated = True` (→ Step 2a), or no match (→ Step 2b).

### Step 2a: Require authentication on the view

In `backend/ingest/views.py`, replace `permission_classes = []` with
`permission_classes = [IsAuthenticated]` (import from
`rest_framework.permissions`). Add a two-line comment above it explaining why
the default must be restated: the authenticator abstains on a missing header,
and without a permission class an anonymous request reaches `post()` and
500s on `request.tenant_id`; the OTLP receiver answers this case 401.

DRF turns a failed permission check into `NotAuthenticated` (401) when the
first authenticator defines `authenticate_header`, which this one does — so
the `WWW-Authenticate: Bearer realm="ingest"` header rides along.

**Verify**: run the targeted test command → the existing tests still pass.

### Step 2b (only if Step 1 found no `is_authenticated`): Refuse in the authenticator

In `IngestKeyAuthentication.authenticate`, replace `return None` on a
non-Bearer header with `raise AuthenticationFailed("Missing ingest key")`.
Keep the message generic. Add a comment: abstaining would hand the request to
`post()` unauthenticated because the view has no permission class; this
endpoint has exactly one credential type, so a missing one is a refusal, not
an abstention.

**Verify**: run the targeted test command → existing tests pass.

### Step 3: Pin the behaviour

Append to `backend/tests/test_ingest_surface_isolation.py`:

```python
def test_a_missing_key_is_refused_identically_to_a_bad_one(client):
    """No header at all must not reach the view: it would 500 on request.tenant_id."""
    response = client.post(INGEST_URL, data={"records": []}, content_type="application/json")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Bearer realm="ingest"'


def test_a_non_bearer_scheme_is_refused_with_401(client):
    response = client.post(
        INGEST_URL,
        data={"records": []},
        content_type="application/json",
        HTTP_AUTHORIZATION="Basic YWJjOmRlZg==",
    )
    assert response.status_code == 401
```

Before applying Step 2, these tests must fail with a 500 (run them once
against the unmodified view to confirm the bug is real — expected:
`assert 500 == 401`). After Step 2 they pass.

**Verify**: targeted test command → `... passed`, including the two new tests.

### Step 4: Full gate

**Verify**: `make lint` → `All checks passed!`; `make test` → all pass.

## Test plan

- New tests (Step 3) in `backend/tests/test_ingest_surface_isolation.py`,
  modelled on `test_unknown_key_is_rejected_identically_to_a_missing_one`:
  missing header → 401 with the ingest realm header; non-Bearer scheme → 401.
- Existing `test_revoked_key_is_rejected_on_the_hook_endpoint` and
  `test_unknown_key_is_rejected_identically_to_a_missing_one` must keep
  passing (they prove the good-key and bad-key paths are unchanged).
- `test_hook_endpoint_contract.py::test_the_endpoint_refuses_a_session_cookie`
  must keep passing (authenticator list unchanged).

## Done criteria

- [ ] `make lint` exits 0
- [ ] `make test` exits 0; the two new tests exist and pass
- [ ] `grep -n "permission_classes = \[\]" backend/ingest/views.py` returns no match (Step 2a) — or, for Step 2b, `grep -n "return None" backend/ingest/views.py` shows no `return None` inside `IngestKeyAuthentication.authenticate`
- [ ] `git status` shows only the two in-scope files modified
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back if:

- `backend/ingest/views.py:148-151` no longer reads as excerpted (drift).
- Step 1 finds `IngestPrincipal` lacks `is_authenticated` **and** Step 2b
  makes `test_hook_endpoint_contract.py` or any `test_ingest_surface_isolation.py`
  test fail for a reason other than the two new tests.
- The new tests still return 500 after Step 2 — something else in the request
  path is raising; do not add try/except around `post()`.

## Maintenance notes

- Any future view on the ingest surface must restate a permission class; the
  project default is not enough because `IngestKeyAuthentication` abstains on
  a missing header. Consider a shared base class if a third ingest view appears.
- Reviewer: check the 401 carries `WWW-Authenticate: Bearer realm="ingest"`
  (not `otlp`) — the realms differ by design, the status does not.
- Deferred: the OTLP receiver and this view could share one `_unauthorized`
  helper; not worth coupling an async plain-Django view to DRF for it.
