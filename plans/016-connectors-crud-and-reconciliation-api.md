# Plan 016: Connectors can be created, probed and reconciled through the API, and the finished Connectors and Reconciliation screens stop saying "not wired up"

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/connectors/ backend/config/urls.py backend/tests/test_connectors_api.py web/src/views/ConnectorsView.vue web/src/views/SettingsView.vue web/src/api/queries.ts web/src/api/types.ts schema.yaml`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED — this is a credential write path. A connection bound to the wrong tenant, or a secret echoed back in a response, is a security defect, not a bug.
- **Depends on**: none
- **Category**: direction
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`backend/connectors/` ships a provider registry (Mistral, DeepSeek, AWS Bedrock,
Google Vertex Agent Engine, Anthropic Claude Code), an encrypted per-tenant
credential store (`ConnectorConnection`), sync tasks scheduled every 30 minutes,
and a finished, tested reconciliation function that compares the vendor's
dollars to Tokenomics's own derived cost per provider. None of it is reachable: no
route creates a `ConnectorConnection`, so the three beat jobs poll tables that
are structurally empty, and the SPA's Connectors page and the Reconciliation
panel on the Data policy page both render an honest "not wired up yet" state
when their fetches 404.

Reconciliation is the proof point the product's positioning rests on ("cost is
derived, not trusted" — the derived number is only defensible if it can be
shown next to the invoice). After this plan an admin can add a provider
credential, have it probed before it is stored, see sync status, and see the
vendor-vs-derived drift per provider — all through the existing SPA, which
already calls exactly these endpoints.

## Current state

Files and their roles:

- `backend/connectors/base.py` — provider registry: `BaseProvider` (`key`,
  `display_name`, `namespace`, `capabilities`, abstract `probe()`),
  `UsageProvider`, `ManagedAgentProvider`, `ProbeResult`, `available()`,
  `get(key)`.
- `backend/connectors/generic.py` — `ConnectorConnection` model (encrypted
  creds), `build_provider(connection)`, `sync_connection`.
- `backend/connectors/secrets.py` — `encrypt`/`decrypt` via `MultiFernet` over
  `settings.CRYPTOGRAPHY_KEYS`.
- `backend/connectors/reconcile.py` — `reconciliation_by_provider(tenant_id, start, end)`.
- `backend/connectors/tasks.py` — Celery sync tasks (unchanged by this plan).
- `backend/config/urls.py` — the URLconf; connectors has no mount today.
- `backend/tenants/views.py` — `PolicyView` is the exemplar for a tenant-scoped
  settings view with a per-method permission split.
- `web/src/views/ConnectorsView.vue`, `web/src/views/SettingsView.vue`,
  `web/src/api/queries.ts` (`useConnectors`, `useReconciliation`),
  `web/src/api/types.ts` — the SPA side, already written against the paths
  below.

The provider contract, `backend/connectors/base.py:190-201` and `:223-251`:

```python
@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Whether a credential works, in the shape the onboarding UI renders."""
    ok: bool
    hint: str = ""
    detail: dict[str, str] = field(default_factory=dict)

class BaseProvider(ABC):
    key: str = ""
    display_name: str = ""
    namespace: str = ""
    capabilities: frozenset[Capability] = frozenset()
    ...
    @abstractmethod
    def probe(self) -> ProbeResult:
        """Check the credential without pulling a full period."""
```

`available()` at `base.py:354-358` returns registered classes sorted by key.
Every concrete provider exposes a classmethod with this exact signature
(`providers/mistral.py:88`, `bedrock.py:327`, `deepseek.py:69`, `vertex.py:255`):

```python
    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
```

The model, `backend/connectors/generic.py:78-141` (abridged):

```python
class ConnectorConnection(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="connector_connections")
    provider = models.CharField(max_length=64)          # the `base` registry key
    config = models.JSONField(default=dict, blank=True)  # non-secret constructor input
    creds_encrypted = models.BinaryField(null=True, blank=True)
    enabled = models.BooleanField(default=True)
    last_error = models.TextField(blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["tenant", "provider"], name="connectors_connection_unique")]

    def set_creds(self, creds: dict) -> None:
        self.creds_encrypted = encrypt(json.dumps(creds))

    @property
    def creds(self) -> dict: ...
```

`build_provider` at `generic.py:219-235` looks the class up via `base.get` and
calls `from_config(tenant_id=..., creds=..., config=...)`.

The reconciliation function, `backend/connectors/reconcile.py:24-61`, returns
`{provider: {vendor_micros, derived_micros, delta_micros, rows, provisional}}`
over `[start, end]` inclusive. Note `reconcile.py:59` re-queries per provider
for `provisional`; acceptable for a settings page, do not put it on a hot path.

What the SPA expects — `web/src/views/ConnectorsView.vue:1-11`:

```
 * ... This page is written against the endpoint those would want (GET/POST
 * `/settings/connectors`, POST `/connectors/{provider}/probe`), and renders an
 * honest "coming soon" state when the fetch 404s ...
```

`web/src/api/queries.ts:176-199` fetches `orgPath(slug, 'settings/connectors')`
and `orgPath(slug, 'settings/connectors/reconciliation' + windowQuery)`, both
with `retry: false`. `web/src/api/types.ts:330-372` defines
`ConnectorDescriptor {key, display_name, kind: 'managed_agent'|'usage', capabilities: string[]}`,
`ConnectorConnection {provider, enabled, synced_at, last_error, last_error_at}`,
`ConnectorListResponse {available, connections}`, `ConnectorProbeResponse {ok, hint, detail}`,
`ProviderReconciliation {provider, vendor_micros, derived_micros, delta_micros, rows, provisional}`.
Match these names exactly; the SPA is the contract.

Exemplar for a tenant-scoped settings view with method-split permissions,
`backend/tenants/views.py:212-249` (`PolicyView`): `throttle_scope`,
`get_permissions()` returning `[HasTenantAccess(), CanChangePolicy()]` for
PATCH and `[HasTenantAccess()]` for GET, `@extend_schema` per method.
Permissions live in `backend/accounts/permissions.py` (`HasTenantAccess`,
`IsTenantAdmin`, `IsTenantOwner`). Throttle scopes are declared in
`backend/config/settings/base.py:237-246` (`settings_write: 30/min`,
`analytics: 300/min`).

The URLconf, `backend/config/urls.py:24-27`:

```python
    path("api/v1/orgs/<slug:tenant_slug>/", include("analytics.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/", include("focus.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/settings/", include("tenants.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/identity/", include("identity.urls")),
```

The tenant-isolation sweep (`backend/tests/test_tenant_isolation.py:19-47`)
discovers every route containing `tenant_slug` and substitutes `x`/`1` for
remaining `<slug:>`/`<str:>`/`<int:>` converters, so a `<str:provider>` path
segment needs no fixture work.

Test fixture for encryption, `backend/tests/test_connector_sync_generic.py:34-41`:

```python
@pytest.fixture
def fernet_keys(settings):
    import base64
    key = base64.urlsafe_b64encode(b"a" * 32).decode()
    settings.CRYPTOGRAPHY_KEYS = [key]
    return key
```

and a stub provider registered into `connectors.base`'s registry
(`test_connector_sync_generic.py:44-60`) — reuse that pattern rather than
calling a real vendor.

Conventions: comments say why, not what; money is integer micros; every metric
returned to the SPA is an envelope only where the SPA types say so — the
reconciliation types above are raw micros/nulls by design (they are inputs to a
comparison, not displayed spend), so keep them raw. No AI attribution in
commits (CLAUDE.md).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up` | postgres, redis, clickhouse healthy |
| Migrate | `make migrate` | "No migrations to apply." or applied |
| One test file | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_connectors_api.py -q` | all pass |
| Isolation sweep | same env + `.venv/bin/pytest backend/tests/test_tenant_isolation.py -q` | all pass, new routes listed in ids |
| Full backend | `make test` | 1352+ passed |
| Lint | `make lint` | "All checks passed!" |
| Schema | `make schema` | `schema.yaml` diff adds only the three new paths |
| Web | `make web-check` | lint, vitest, vue-tsc, vite build all pass |
| Everything | `make check` | green |

## Scope

**In scope** (the only files you should create/modify):
- `backend/connectors/views.py` (create)
- `backend/connectors/serializers.py` (create)
- `backend/connectors/urls.py` (create)
- `backend/config/urls.py` (one `include` line)
- `backend/tests/test_connectors_api.py` (create)
- `schema.yaml` (regenerated)
- `web/src/views/ConnectorsView.vue`, `web/src/views/SettingsView.vue` (remove the "not wired" branches; add the add/remove form)
- `web/src/api/queries.ts` (add `useCreateConnector`, `useDeleteConnector`, `useProbeConnector`; remove `retry: false` and the "pending backend wiring" comments)
- `web/src/api/types.ts` (comment cleanup; add request types)

**Out of scope** (do NOT touch):
- `backend/connectors/generic.py`, `tasks.py`, `providers/*`, `reconcile.py` — the engine is finished; if it appears to need a change, STOP.
- `backend/tenants/models.py` `AnthropicConnection` and `backend/connectors/litellm.py` `LiteLLMConnection` — these two are one-to-one models with their own probe/poll paths and deserve their own follow-up; this plan covers the generic registry only. Say so in the view docstring.
- `backend/config/celery.py` — schedules are correct once rows exist.

## Git workflow

- Branch: `advisor/016-connectors-api`
- Conventional subjects, e.g. `feat(connectors): expose connections, probe and reconciliation over REST`
- No `Co-Authored-By`/`Claude-Session`/"Generated with" trailers — CLAUDE.md forbids them.
- Do NOT push or open a PR unless the operator instructed it.

## Steps

### Step 1: Serializers

Create `backend/connectors/serializers.py`:

- `ConnectorDescriptorSerializer` — `key`, `display_name`, `kind` (derive:
  `"managed_agent"` when `issubclass(cls, base.ManagedAgentProvider)` else
  `"usage"`), `capabilities` (list of `str(c)` for `cls.capabilities`, sorted).
- `ConnectorConnectionSerializer` — read-only: `provider`, `enabled`,
  `synced_at`, `last_error`, `last_error_at`, plus `config` (non-secret, useful
  for the UI to show region/project). **Never** include `creds_encrypted`,
  `creds`, or any key of the credential dict.
- `ConnectorCreateSerializer` — `provider` (`ChoiceField` over
  `[c.key for c in base.available()]`), `creds` (`DictField`, write-only),
  `config` (`DictField`, default `{}`).
- `ConnectorProbeSerializer` — same fields as create; `ProbeResultSerializer`
  — `ok`, `hint`, `detail`.
- `ProviderReconciliationSerializer` — `provider`, `vendor_micros` (nullable
  int), `derived_micros`, `delta_micros`, `rows`, `provisional`;
  `ReconciliationResponseSerializer` — `start`, `end`, `providers` (many).

**Verify**: `.venv/bin/ruff check backend/connectors/serializers.py` → All checks passed!

### Step 2: Views

Create `backend/connectors/views.py` with three `APIView`s, modelled on
`tenants/views.py:212-249`:

- `ConnectorListView` at `settings/connectors`:
  - `get_permissions`: GET → `[HasTenantAccess()]` (any member may see which
    providers are connected — it is organisation configuration, not personal
    data); POST → `[HasTenantAccess(), IsTenantAdmin()]`.
  - `throttle_scope = "settings_write"` for POST, `"analytics"` for GET
    (set `throttle_scope` dynamically in `get_throttles`, or split into two
    views on the same path — either is fine; keep it simple).
  - GET returns `{"available": [...descriptors...], "connections": [...]}`
    for `ConnectorConnection.objects.filter(tenant=request.tenant).order_by("provider")`.
  - POST validates with `ConnectorCreateSerializer`, then **probes before
    saving**: build the provider via `base.get(provider).from_config(tenant_id=request.tenant.pk, creds=creds, config=config)` and call `.probe()`. If `not result.ok` → 400 with `{"detail": result.hint or "Credential rejected", "probe": {...}}` and nothing stored. Catch `base.ProviderError` (incl. `CredentialError`) → 400; catch `RateLimited` → 429 with `Retry-After`; any other exception from the vendor client → 502 with a generic message (never the exception text — it may contain the key). On success, `update_or_create` on `(tenant, provider)` setting `config`, `enabled=True`, clearing `last_error*`, then `set_creds(creds)` and `save()`. Return 201 with `ConnectorConnectionSerializer`.
- `ConnectorDetailView` at `settings/connectors/<str:provider>`: DELETE
  (admin) → 204 or 404 (`filter(tenant=request.tenant, provider=provider)`;
  404 for a foreign tenant's provider is automatic via `HasTenantAccess`).
  Optional PATCH `{"enabled": bool}` (admin) — include it; the SPA type has
  `enabled`.
- `ConnectorProbeView` at `connectors/<str:provider>/probe`: POST (admin),
  body `{creds, config}`; runs the same probe logic **without** storing;
  returns `ProbeResultSerializer` with 200 whether ok or not (the UI renders
  `hint`). Mount it under the tenant slug so the isolation sweep covers it.

Factor the probe-and-classify logic into one private helper used by both POST
paths so the error mapping is written once.

Docstring on the module: why connections are admin-gated, why probe-before-save
(a bad key surfacing hours later as `last_error` is the failure mode this
prevents), and that `AnthropicConnection`/`LiteLLMConnection` are deliberately
not covered here.

**Verify**: `.venv/bin/ruff check backend/connectors` → All checks passed!

### Step 3: Routes

Create `backend/connectors/urls.py`:

```python
urlpatterns = [
    path("settings/connectors", views.ConnectorListView.as_view(), name="connectors"),
    path("settings/connectors/reconciliation", views.ReconciliationView.as_view(), name="connectors-reconciliation"),
    path("settings/connectors/<str:provider>", views.ConnectorDetailView.as_view(), name="connector-detail"),
    path("connectors/<str:provider>/probe", views.ConnectorProbeView.as_view(), name="connector-probe"),
]
```

Order matters: `reconciliation` must be declared before `<str:provider>` or it
is captured as a provider name.

Add to `backend/config/urls.py` after the `tenants.urls` include:

```python
    path("api/v1/orgs/<slug:tenant_slug>/", include("connectors.urls")),
```

**Verify**: `DATABASE_URL=... .venv/bin/python backend/manage.py show_urls 2>/dev/null | grep connectors` (if `show_urls` is unavailable, run the isolation sweep in Step 5 and confirm four new ids appear).

### Step 4: Reconciliation view

`ReconciliationView` (GET, `[HasTenantAccess()]`, `throttle_scope="analytics"`):
parse `start`/`end` query params the way the analytics views do — find the
window helper used by `analytics/views.py` (`self.window(request)` on
`TenantScopedView`, which yields `window.start`/`window.end` dates) and reuse
it, or accept ISO dates with a 30-day default. Call
`reconciliation_by_provider(request.tenant.pk, start, end)` and return
`{"start", "end", "providers": [{"provider": k, **v} for k, v in result.items()]}`.

**Verify**: covered by tests in Step 5.

### Step 5: Tests — `backend/tests/test_connectors_api.py`

Use `make_tenant`, `make_user`, `make_member` from `backend/tests/conftest.py`
and the login pattern from `backend/tests/test_session_panel_view.py` (Django
test `client.force_login`). Register a stub provider the way
`test_connector_sync_generic.py:44-60` does (`monkeypatch.setitem(base._REGISTRY, STUB_KEY, StubUsageProvider)`
— check the exact registry name in `base.py`), with a `probe()` that returns
`ProbeResult(ok=True)` unless `creds["admin_key"] == "bad"`. Use the
`fernet_keys` fixture shape from that file.

Cases:
1. `test_available_lists_registry_and_connections_are_empty_for_a_new_tenant` (GET 200, `available` includes the stub with `kind == "usage"`).
2. `test_admin_creates_a_connection_and_the_secret_never_appears_in_any_response` — POST 201; then GET; assert the raw key string is absent from `response.content` of both, and `ConnectorConnection.objects.get(...).creds == creds` (decrypts server-side).
3. `test_a_rejected_probe_stores_nothing` — POST with `admin_key: "bad"` → 400, `ConnectorConnection.objects.count() == 0`.
4. `test_probe_endpoint_does_not_store` — POST probe → 200 `{"ok": true}`, count stays 0.
5. `test_a_plain_member_cannot_create_or_delete` — POST/DELETE → 403 (own tenant, insufficient role — 403 is correct here; the 404 rule is for *foreign* tenants).
6. `test_delete_removes_the_connection` — 204 then GET shows none; deleting a foreign tenant's provider as a member of another tenant → 404 (sweep covers GET; assert DELETE explicitly).
7. `test_reconciliation_returns_per_provider_rows` — create two `ProviderDay` rows (see `test_connector_sync_generic.py` for the constructor fields) with vendor/derived micros; GET → `delta_micros == derived - vendor`, `rows == 2`.
8. `test_vendor_exception_text_is_not_echoed` — stub `probe()` raising `RuntimeError("sk-secret-in-message")` → 502 and the string is absent from the body.

**Verify**: `... .venv/bin/pytest backend/tests/test_connectors_api.py backend/tests/test_tenant_isolation.py -q` → all pass; the sweep's ids include `connectors`, `connectors-reconciliation`, `connector-detail`, `connector-probe`.

### Step 6: Schema

`make schema`. Inspect `git diff schema.yaml`: only the new paths and
components should appear. If a hunk removing `- ht` from a `lang` enum appears,
revert that hunk (`git checkout -p schema.yaml` on that hunk) — it is
locale-data drift unrelated to this plan.

**Verify**: `git diff --stat schema.yaml` shows additions; `make lint` passes.

### Step 7: SPA

- `web/src/api/types.ts`: delete the "NOT yet wired" note (`:322-328`) and the
  "(pending backend wiring)" suffixes; add `ConnectorCreateRequest {provider, creds: Record<string,string>, config?: Record<string,string>}`.
- `web/src/api/queries.ts`: remove `retry: false` from `useConnectors` and
  `useReconciliation` and the comment block above them; add mutations
  `useCreateConnector(slug)` (POST `settings/connectors`),
  `useDeleteConnector(slug)` (DELETE `settings/connectors/{provider}`),
  `useProbeConnector(slug)` (POST `connectors/{provider}/probe`), each
  invalidating `['connectors', slug]` on success. Model on the existing
  `useUpdateDataPolicy` mutation.
- `web/src/views/ConnectorsView.vue`: delete the `pending` computed and the
  "not wired up yet" `AppPanel`; per available provider render a row: connected
  state (synced_at / last_error via `formatTimestamp`) with a Remove button
  (admin only — gate on `session.role` like `SettingsView.vue:41`), or a
  compact form (fields driven by a small per-provider map of credential/config
  field names: `mistral: creds.admin_key, config.workspace_id`; `deepseek: creds.api_key`;
  `aws_bedrock: creds.access_key_id, creds.secret_access_key, config.region`;
  `google_vertex_agent_engine: creds.service_account_json, config.project, config.location`;
  `anthropic_claude_code: creds.admin_key` — confirm each against the provider's
  `from_config` before finalising) with a Test (probe) button showing
  `hint`, and a Connect button. Never echo the credential back after submit.
  Error handling via `ApiError` as elsewhere.
- `web/src/views/SettingsView.vue`: remove `reconciliationPending` and the
  "not wired" comment/branch (`:35-37`, `:280-283`); the panel already renders
  the rows.
- Add `web/src/views/ConnectorsView.spec.ts` modelled on
  `web/src/views/SettingsView.spec.ts`: renders available providers, submitting
  the form calls the create mutation, a `hint` from probe is displayed.

**Verify**: `make web-check` → all green.

### Step 8: Full gate

**Verify**: `make check` → lint, backend tests, web all pass.

## Test plan

- New: `backend/tests/test_connectors_api.py` (8 cases above) and
  `web/src/views/ConnectorsView.spec.ts`.
- Pattern: `backend/tests/test_session_panel_view.py` (client + fixtures),
  `backend/tests/test_connector_sync_generic.py` (stub provider, fernet keys).
- Existing sweeps that must stay green: `test_tenant_isolation.py`,
  `test_role_sweep.py`.

## Done criteria

- [ ] `make check` exits 0
- [ ] `... pytest backend/tests/test_connectors_api.py -q` → 8 passed
- [ ] `grep -rn "not wired\|pending backend wiring\|coming soon" web/src/views/ConnectorsView.vue web/src/views/SettingsView.vue web/src/api/queries.ts web/src/api/types.ts` returns no matches
- [ ] `grep -n "creds_encrypted\|\.creds\b" backend/connectors/serializers.py` returns no matches (secrets never serialised)
- [ ] `schema.yaml` contains `/api/v1/orgs/{tenant_slug}/settings/connectors` and `.../reconciliation`
- [ ] No files outside the in-scope list are modified (`git status`)
- [ ] `plans/README.md` status row updated

## STOP conditions

- The SPA types at `web/src/api/types.ts:330-372` differ from the shapes quoted above (the contract moved).
- `base.available()` or `from_config` signatures differ from the excerpts.
- A provider's `probe()` requires network access in a way the stub pattern cannot isolate in tests.
- You find yourself needing to change `generic.py`, `tasks.py` or any `providers/*` file.
- `make schema` produces changes to paths other than the new ones (beyond the known `- ht` hunk).

## Maintenance notes

- Adding a provider to the registry makes it appear in `available` with no
  view change; the SPA's per-provider field map is the one place that must be
  extended, and it should eventually be driven by a descriptor field on the
  provider class (`credential_fields`) — deferred here to keep the plan bounded.
- `AnthropicConnection` and `LiteLLMConnection` still have no CRUD; a follow-up
  should fold them into this surface (they are one-to-one and would fit as
  `provider="anthropic"`/`"litellm"` rows if their models were migrated).
- Plan 024 (audit trail) should record connector create/delete as privileged actions.
- Reviewer: check every response serializer field list against the model for
  anything credential-shaped; check the 502 path never includes `str(exc)`.
