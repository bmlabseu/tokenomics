# Plan 024: Every privileged action leaves an append-only, tenant-scoped audit event

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**:
> `git diff --stat 2769e24..HEAD -- backend/tenants/views.py backend/onboarding/views.py backend/identity/views.py backend/tenants/admin.py backend/config/settings/base.py backend/config/urls.py web/src/views/SettingsView.vue`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: LOW
- **Depends on**: none (plan 013 adds a request id; until it lands, record `None`)
- **Category**: security
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

Tokenomics's positioning is that reporting granularity, the minimum group size and
content-collection flags are enforced controls a works council can rely on.
Today an owner can widen any of them, an admin can rotate the fleet's ingest
key, attach a measured account to a named person, or invite someone — and no
record of who did it, when, or from what value exists anywhere. Django admin's
`LogEntry` covers admin-site edits only, not the REST API the SPA uses. The
first question a DPA, works council or SOC 2 auditor asks — "show me every
time individual reporting was switched on, and by whom" — cannot be answered.

The `organizations:audit-log` feature flag is already declared as a Tokenomics Cloud
feature (`backend/config/settings/base.py:100`). Per CLAUDE.md's open-core
boundary, the *substrate* — append-only rows and the write helper — belongs in
this repository so that the open build is auditable too; the cloud overlay may
add export, retention and richer presentation on top. After this plan, every
privileged write in core produces exactly one `AuditEvent`, owners and admins
can read them, and later plans (016–020) have a vocabulary to record their own
actions with.

## Current state

There is no audit model. `grep -rn "class .*Audit\|AuditLog\|LogEntry\|simple_history" backend --include='*.py' | grep -v /tests/` returns nothing.

### The privileged views that must record an event

`backend/tenants/views.py:212-249` — the data policy, writable by the owner:

```python
class PolicyView(APIView):
    ...
    def get_permissions(self):
        if self.request.method == "PATCH":
            return [HasTenantAccess(), CanChangePolicy()]
        return [HasTenantAccess()]
    ...
    @extend_schema(request=DataPolicySerializer, responses=DataPolicySerializer)
    def patch(self, request, **kwargs):                       # line 235
        params = DataPolicySerializer(data=request.data, partial=True)
        params.is_valid(raise_exception=True)

        policy = request.tenant.policy
        for field, value in params.validated_data.items():
            setattr(policy, field, value)
        policy.save(update_fields=list(params.validated_data))

        # The ingest path caches this per tenant for a minute ...
        scoping.invalidate(request.tenant.pk)

        return Response(DataPolicySerializer(policy).data)
```

The fields it can change (`backend/tenants/models.py:45-87`, `DataPolicy`)
include `reporting_granularity`, `min_group_size`, the `collect_*` flags,
`raw_event_retention_days`, `rollup_retention_days`, `fact_retention_days` and
`works_council_approved_at`. Every one of them is a scalar.

`backend/tenants/views.py:61-79` — invitations, admin-gated with an owner gate
for elevated roles:

```python
class InviteMemberView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin, CanInviteRole]
    throttle_scope = "settings_write"

    @extend_schema(request=InviteMemberSerializer, responses=InvitationResponseSerializer)
    def post(self, request, **kwargs):                        # line 66
        ...
        invitation, token = invites.create_invitation(
            request.tenant, data["email"], invited_by=request.user, role=data["role"]
        )
        _send_invitation_email(invitation, token)
```

`backend/onboarding/views.py:179-198` — ingest-key rotation, which revokes the
previous key and therefore halts every machine still using it:

```python
class KeyView(OnboardingView):
    ...
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(request=IssueKeyRequestSerializer, responses=IngestKeySerializer)
    def post(self, request, **kwargs):                        # line 194
        raw = keys.issue(request.tenant, request.user)
        return Response(
            {"value": raw, "available": True, "label": keys.label_for(request.user)},
            status=status.HTTP_201_CREATED,
        )
```

`backend/identity/views.py` — the identity console (all `IsTenantAdmin`):

- `ConfirmView.post` (`:113-165`, `def post` at `:129`) calls `api.confirm(unresolved, user)` and returns `{"account_id", "user", "method", "confirmed"}`.
- `UnlinkView.delete` (`:167-190`, `def delete` at `:179`) calls `api.unlink(account)` and returns 204.
- `DomainListView.post` (`:197-235`, `def post` at `:220`) adds a verified-domain candidate; its docstring already calls it "an administrative act with a record rather than a setting" — the record does not exist yet.
- `DomainDetailView.delete` (`:237-`, `def delete` at `:242`) removes one.

`backend/tenants/admin.py:50-62` — `DeveloperAdmin` exposes
`excluded_from_reporting` (the GDPR objection flag) as a plain list field; the
only write path today is the admin site, which is out of this plan's scope
(plan 017 adds the API write path and must call the helper).

### How views know the actor and tenant

`backend/accounts/permissions.py:12-50` — `HasTenantAccess.has_permission`
resolves `tenant_slug` and sets `request.tenant` and `request.membership`
(`:35-36` for the not-a-member case, `:49-50` for a member). The actor is
`request.user`. Nothing sets `request.request_id` today;
`backend/common/exceptions.py:20` reads it defensively:

```python
request_id = getattr(request, "request_id", None) or uuid.uuid4().hex[:16]
```

Plan 013 introduces a request-id middleware that sets that attribute; until
then the helper records `None`.

### The append-only base to mirror

`backend/attribution/models.py:31,64-76`:

```python
class Immutable(RuntimeError):
    ...

class _AppendOnly(models.Model):
    """Rows that may be inserted and read, never updated or deleted."""

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise Immutable(f"{type(self).__name__} is append-only; create a new row")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise Immutable(f"{type(self).__name__} is append-only; it cannot be deleted")
```

It is private to `attribution`. Do not import it across apps — copy the
pattern (it is nine lines) so `audit` has no dependency on the attribution
engine.

### Routing, settings and feature flags

`backend/config/urls.py:24-28`:

```python
    path("api/v1/orgs/<slug:tenant_slug>/", include("analytics.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/settings/", include("tenants.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/identity/", include("identity.urls")),
    path("api/v1/orgs/<slug:tenant_slug>/onboarding/", include("onboarding.urls")),
```

`backend/tenants/urls.py:6-9` currently holds two routes (`members/invite`,
`policy`). `backend/config/settings/base.py:69` builds `INSTALLED_APPS` from
`DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS`; the new app is appended to
`LOCAL_APPS` (find it with `grep -n "^LOCAL_APPS" backend/config/settings/base.py`).
`base.py:95-110` declares `TOKENOMICS_FEATURES`, with `"organizations:audit-log": False`
at `:100`. `base.py:234` sets `DEFAULT_PERMISSION_CLASSES` to `IsAuthenticated`
and `:247` the exception handler. There is no `DEFAULT_PAGINATION_CLASS`; the
list endpoint below paginates by hand with `limit`/`before` parameters.

The SPA reads flags through `web/src/stores/session.ts:32-34`:

```ts
  function hasFeature(name: string): boolean {
    return features.value[name] === true
  }
```

`web/src/views/SettingsView.vue` composes `AppPanel` sections (imports at
`:15-19`; panels from `:131`, `:171`, `:228`, `:274`).

### Test conventions

`backend/tests/conftest.py:13-40` provides `make_tenant(slug, **policy_kwargs)`,
`make_user(email)`, `make_member(user, tenant, role=Role.ADMIN)` and
`tenant_a`/`tenant_b`/`user_b`. `backend/tests/test_onboarding.py:20-60` shows
the `as_member`/`as_admin` logged-in client fixtures and `force_login`.
`backend/tests/test_tenant_isolation.py:20-70` sweeps every route whose
pattern contains `tenant_slug` and asserts a foreign tenant gets 404; `<int:>`
converters are substituted with `1`, so a new route with only slug/int params
needs no fixture change. Test names are sentences
(`test_the_agent_names_itself_to_the_hook`). Comments explain why, not what.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up` | postgres/redis/clickhouse healthy |
| Postgres migrations | `make migrate` | "No migrations to apply" after yours is applied |
| One test file | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/<file> -q` | all pass |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` + "already formatted" |
| Schema | `make schema` | `schema.yaml` diff limited to the new `audit` path |
| SPA | `make web-check` | lint, vitest, vue-tsc and build all exit 0 |
| Everything | `make check` | exit 0 |

If `make schema` also drops an unrelated `- ht` line from a language enum,
revert that hunk; it is locale-data drift, not part of this plan.

## Scope

**In scope** (the only files you should create or modify):
- `backend/audit/__init__.py`, `apps.py`, `models.py`, `migrations/0001_initial.py`, `record.py`, `serializers.py`, `views.py`, `urls.py` (create)
- `backend/config/settings/base.py` — add `"audit"` to `LOCAL_APPS`
- `backend/config/urls.py` — mount `audit.urls` under `api/v1/orgs/<slug:tenant_slug>/settings/audit`
- `backend/tenants/views.py` — `PolicyView.patch`, `InviteMemberView.post`
- `backend/onboarding/views.py` — `KeyView.post`
- `backend/identity/views.py` — `ConfirmView.post`, `UnlinkView.delete`, `DomainListView.post`, `DomainDetailView.delete`
- `schema.yaml` (regenerated)
- `backend/tests/test_audit_trail.py` (create)
- `web/src/api/types.ts`, `web/src/api/queries.ts`, `web/src/components/AuditLog.vue` (create), `web/src/components/AuditLog.spec.ts` (create), `web/src/views/SettingsView.vue`

**Out of scope** (do NOT touch, even though they look related):
- `backend/tenants/admin.py` — the Django-admin write of `excluded_from_reporting` stays as is; plan 017 adds the API path and records the event there.
- `backend/attribution/models.py` — do not export or reuse `_AppendOnly`; copy the pattern.
- Any request-id middleware — plan 013 owns it. Record `getattr(request, "request_id", None)`.
- Export (CSV), retention of audit rows, and alerting — cloud-overlay features behind `organizations:audit-log`; this plan ships the substrate and a read-only list.
- Connector, member-management, period-close and installation views — they do not exist yet; plans 016/018/019/020 must call `audit.record` using the vocabulary in Step 2.

## Git workflow

- Branch: `advisor/024-audit-trail`
- Commits per step, conventional subjects, e.g. `feat(audit): append-only audit events for privileged actions`, `test(audit): every privileged view records exactly one event`.
- No `Co-Authored-By`, `Claude-Session` or "Generated with" lines — CLAUDE.md forbids agent attribution in this repository.
- Do NOT push or open a PR unless the operator instructed it.

## Steps

### Step 1: Create the `audit` app with an append-only model

Create `backend/audit/apps.py` (`AuditConfig`, `name = "audit"`) and
`backend/audit/models.py`:

```python
class Immutable(RuntimeError):
    """Raised on any attempt to update or delete an audit row."""


class AuditEvent(models.Model):
    """One privileged action, recorded once and never edited.

    Append-only at the model layer, not only by convention: an audit trail
    that can be tidied after the fact is worth nothing to the works council
    that asked for it.
    """

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.PROTECT, related_name="audit_events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    # Kept alongside the FK: a deleted or renamed account must not erase who acted.
    actor_label = models.CharField(max_length=254)
    action = models.CharField(max_length=64, db_index=True)
    target_type = models.CharField(max_length=64)
    target_id = models.CharField(max_length=64, blank=True)
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    request_id = models.CharField(max_length=32, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["tenant", "created_at"]), models.Index(fields=["tenant", "action"])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise Immutable("AuditEvent is append-only; create a new row")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise Immutable("AuditEvent is append-only; it cannot be deleted")
```

Use `on_delete=models.PROTECT` on `tenant` deliberately: tenant deletion (a
future plan) must decide what happens to the trail explicitly rather than
cascading it away. Add `"audit"` to `LOCAL_APPS` in
`backend/config/settings/base.py`. Generate the migration:

`cd backend && ../.venv/bin/python manage.py makemigrations audit`

**Verify**: `make migrate` → applies `audit.0001_initial`; then
`cd backend && ../.venv/bin/python manage.py makemigrations --check --dry-run` → exit 0, "No changes detected".

### Step 2: The write helper and the action vocabulary

Create `backend/audit/record.py`:

```python
SECRET_FIELDS = frozenset({"token", "secret", "key", "password", "credentials", "raw"})
MASK = "***"

class Action(models.TextChoices):   # or a plain frozenset of strings
    POLICY_CHANGED = "policy.changed"
    INVITATION_CREATED = "member.invited"
    INVITATION_REVOKED = "member.invitation_revoked"      # plan 019
    MEMBER_ROLE_CHANGED = "member.role_changed"           # plan 019
    MEMBER_REMOVED = "member.removed"                     # plan 019
    INGEST_KEY_ROTATED = "ingest_key.rotated"
    READ_API_KEY_ISSUED = "read_api_key.issued"           # plan 019
    READ_API_KEY_REVOKED = "read_api_key.revoked"         # plan 019
    IDENTITY_CONFIRMED = "identity.confirmed"
    IDENTITY_UNLINKED = "identity.unlinked"
    DOMAIN_ADDED = "identity.domain_added"
    DOMAIN_REMOVED = "identity.domain_removed"
    REPORTING_OBJECTION_SET = "developer.reporting_objection_set"   # plan 017
    CONNECTOR_CREATED = "connector.created"               # plan 016
    CONNECTOR_DELETED = "connector.deleted"               # plan 016
    PERIOD_CLOSED = "attribution.period_closed"           # plan 018
    INSTALLATION_CREATED = "vcs.installation_created"     # plan 020
    INSTALLATION_REMOVED = "vcs.installation_removed"     # plan 020
    INSTALLATION_SECRET_ROTATED = "vcs.installation_secret_rotated"  # plan 020


def record(request, action: str, target, *, target_id="", before=None, after=None) -> AuditEvent:
    """Write one event for the action `request.user` just performed on `request.tenant`.

    `before`/`after` take dicts of scalar fields only; anything whose key
    names a secret is masked, so a mis-called helper can never put a key or
    token into the trail.
    """
```

Implementation notes for `record`:
- `target` may be a model instance or a string; store `type(target).__name__` (or the string) and `str(pk)`.
- `_scrub(mapping)`: keep only `str/int/float/bool/None` values, coerce `datetime`/`date`/`Decimal` to strings, drop nested structures, and replace the value of any key whose lower-cased name contains a `SECRET_FIELDS` word with `MASK`.
- `actor_label = getattr(request.user, "email", "") or str(request.user)`.
- `request_id = getattr(request, "request_id", None)` (plan 013 populates it).
- Wrap nothing in try/except: a failure to record must fail the request. An audit write that can be swallowed is not an audit.
- Keep the list of actions above verbatim — plans 016–020 reference these strings by name.

**Verify**: `.venv/bin/ruff check backend/audit` → `All checks passed!`

### Step 3: Instrument the existing privileged views

Each call goes inside the view's existing transaction/flow, after validation
and before the response. Exactly one event per successful request.

- `backend/tenants/views.py` `PolicyView.patch` (`:235`): capture
  `before = {f: getattr(policy, f) for f in params.validated_data}` *before*
  the `setattr` loop, `after = params.validated_data`, then
  `record(request, Action.POLICY_CHANGED, policy, before=before, after=after)`.
- `backend/tenants/views.py` `InviteMemberView.post` (`:66`):
  `record(request, Action.INVITATION_CREATED, invitation, after={"email": invitation.email, "role": invitation.role})` — never the token.
- `backend/onboarding/views.py` `KeyView.post` (`:194`):
  `record(request, Action.INGEST_KEY_ROTATED, "IngestKey", after={"label": keys.label_for(request.user)})` — never `raw`. If `keys.issue` returns the key prefix/fingerprint (read `backend/onboarding/keys.py` and `backend/tenants/models.py` `IngestKey`), record the prefix in `after`; it is not secret and lets an operator match the trail to the key table.
- `backend/identity/views.py` `ConfirmView.post` (`:129`):
  `record(request, Action.IDENTITY_CONFIRMED, unresolved.account, after={"user_id": link.user_id, "method": link.method})`.
  Note: plan 010 changes `api.confirm` to raise on a conflict; the record call must sit after the successful link so a refused confirm records nothing.
- `UnlinkView.delete` (`:179`): capture the existing `UserAccount.user_id` before `api.unlink`, then `record(..., Action.IDENTITY_UNLINKED, account, before={"user_id": ...})`.
- `DomainListView.post` (`:220`) and `DomainDetailView.delete` (`:242`): `DOMAIN_ADDED` with `after={"domain": ...}`; `DOMAIN_REMOVED` with `before={"domain": ...}`.

**Verify**: `DATABASE_URL=... .venv/bin/pytest backend/tests/test_onboarding.py backend/tests/test_onboarding_invites.py backend/tests/test_identity_ladder.py backend/tests/test_role_sweep.py -q` → all pass (behaviour unchanged for existing tests).

### Step 4: The read endpoint

`backend/audit/views.py` — `AuditListView(APIView)` with
`permission_classes = [HasTenantAccess, IsTenantAdmin]`, `throttle_scope = "analytics"`,
query params `since`, `until` (ISO dates), `action` (exact match), `limit`
(default 50, max 200) and `before` (an event id for keyset pagination —
rows are ordered `-created_at, -id`). Response:

```json
{"events": [{"id": 12, "created_at": "...", "actor": "owner@acme.example", "action": "policy.changed",
             "target_type": "DataPolicy", "target_id": "3", "before": {...}, "after": {...}, "request_id": null}],
 "next_before": 12}
```

Filter by `tenant=request.tenant` — never by id from the query string.
Declare it with `@extend_schema(responses=AuditPageSerializer)` in
`backend/audit/serializers.py`. Mount in `backend/audit/urls.py` as
`path("", AuditListView.as_view(), name="audit-list")` and in
`backend/config/urls.py` as
`path("api/v1/orgs/<slug:tenant_slug>/settings/audit", include("audit.urls"))`
directly below the `settings/` include at `:26`.

**Verify**: `make schema` → diff adds one path; `git diff --stat schema.yaml` shows only additions (plus the reverted locale hunk if it appeared).
**Verify**: `DATABASE_URL=... .venv/bin/pytest backend/tests/test_tenant_isolation.py -q` → all pass, and the parametrised ids now include `audit-list`.

### Step 5: Tests

Create `backend/tests/test_audit_trail.py` (`pytestmark = pytest.mark.django_db`), modelled on `backend/tests/test_onboarding.py` for fixtures:

- `test_changing_the_policy_records_before_and_after` — owner PATCHes `min_group_size` 5→3; exactly one `AuditEvent` with `action == "policy.changed"`, `before == {"min_group_size": 5}`, `after == {"min_group_size": 3}`, `actor_label` is the owner's email.
- `test_rotating_the_ingest_key_never_records_the_key` — admin POSTs the key endpoint; one event; `json.dumps(event.after)` does not contain the raw key returned in the response.
- `test_inviting_records_the_role_but_not_the_token` — one event; `after["role"]`; no `token` key.
- `test_confirming_and_unlinking_an_identity_are_both_recorded` — drive `ConfirmView` then `UnlinkView`; two events with the expected actions and `target_type == "Account"`.
- `test_adding_and_removing_a_domain_are_recorded`.
- `test_audit_rows_cannot_be_updated_or_deleted` — `event.action = "x"; event.save()` raises `Immutable`; `event.delete()` raises `Immutable`; `AuditEvent.objects.filter(...).update(...)` is documented as the only bypass and is covered by the guard test below.
- `test_secret_shaped_fields_are_masked` — call `record` directly with `after={"api_key": "abc", "label": "l"}`; stored `after == {"api_key": "***", "label": "l"}`.
- `test_a_plain_member_cannot_read_the_trail` — 404 for a member (not 403; `IsTenantAdmin` must not reveal the route).
- `test_the_trail_is_tenant_scoped` — events for `tenant_b` never appear when listing `tenant_a`.
- `test_pagination_walks_newest_first` — create 3 events, `limit=2`, follow `next_before`.
- `test_every_privileged_view_calls_record` — a source-scan guard: read `backend/tenants/views.py`, `backend/onboarding/views.py`, `backend/identity/views.py`; for each class in `{PolicyView, InviteMemberView, KeyView, ConfirmView, UnlinkView, DomainListView, DomainDetailView}` assert the class body text contains `record(` (use `inspect.getsource`). This is what keeps the next contributor from adding a privileged write without an event.
- `test_no_code_updates_audit_rows` — `grep`-style: assert no file under `backend/` (excluding tests) contains `AuditEvent.objects.filter(` followed by `.update(` or `.delete(`.

**Verify**: `DATABASE_URL=... .venv/bin/pytest backend/tests/test_audit_trail.py -q` → 12 passed.

### Step 6: A minimal Settings panel

- `web/src/api/types.ts`: `AuditEvent`, `AuditPage`.
- `web/src/api/queries.ts`: `useAuditLog(slug, {limit, before, action})` using the same `orgPath`/`useQuery` shape as `useSubjectDetail` (`:74-90`).
- `web/src/components/AuditLog.vue`: a table (when, who, action, target, a compact before→after rendering for scalar diffs), "Load older" using `next_before`, `StateBlock` empty state. Render the panel only for admins/owners (the API 404s otherwise; check how `SettingsView.vue` already hides owner-only controls and follow it).
- Gate the *extras* — an "Export CSV" button and a retention note — behind `session.hasFeature('organizations:audit-log')`, rendering the disabled "Available on Tokenomics Cloud" affordance the flag system was designed for (`backend/config/settings/base.py:90-92`). Do not implement export here.
- Mount as the last `AppPanel` in `web/src/views/SettingsView.vue` with title "Audit trail".
- `web/src/components/AuditLog.spec.ts`: renders rows; masked values display as `***`; the Cloud affordance appears when the flag is false. Follow `web/src/components/ContextMeter.spec.ts`'s pattern.

**Verify**: `make web-check` → exit 0.

### Step 7: Full gate

**Verify**: `make check` → exit 0. `git status` shows only in-scope files.

## Test plan

Covered in Step 5 (backend, 12 tests) and Step 6 (one vitest spec). The
existing suites that exercise the instrumented views
(`test_onboarding.py`, `test_onboarding_invites.py`, `test_identity_ladder.py`,
`test_role_sweep.py`, `test_tenant_isolation.py`) must pass unchanged — they
prove instrumentation did not alter any response.

## Done criteria

Machine-checkable. ALL must hold:

- [ ] `make migrate` applies `audit.0001_initial`; `makemigrations --check` reports no changes
- [ ] `make test` exits 0; `backend/tests/test_audit_trail.py` exists with ≥12 passing tests
- [ ] `grep -c "record(" backend/tenants/views.py backend/onboarding/views.py backend/identity/views.py` → 2, 1, 4 respectively (or more)
- [ ] `grep -rn "AuditEvent.objects.filter(.*\.\(update\|delete\)(" backend --include='*.py' | grep -v /tests/` returns nothing
- [ ] `schema.yaml` contains `/api/v1/orgs/{tenant_slug}/settings/audit`
- [ ] `make web-check` exits 0; `web/src/components/AuditLog.vue` mounted in `SettingsView.vue`
- [ ] `make lint` exits 0
- [ ] No files outside the in-scope list are modified (`git status`)
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back (do not improvise) if:

- The code at the locations in "Current state" doesn't match the excerpts (the codebase has drifted since this plan was written).
- `keys.issue` no longer returns only the raw key and you cannot find a non-secret identifier (prefix/fingerprint) to record — do not record the raw key under any circumstances; record `{"label": ...}` only and note it.
- A view in Step 3 wraps its write in a transaction that is rolled back on a later error path and you cannot place `record()` inside the same transaction — an event for an action that did not happen is worse than none.
- Adding `"audit"` to `LOCAL_APPS` triggers an import cycle (`audit.record` must import only `audit.models`; if a view module import of `audit.record` cycles through `accounts`/`tenants`, import the helper inside the function and report the cycle).
- `make schema` produces changes beyond the new path and the known locale hunk.
- Plan 013 has already landed a request-id middleware under a different attribute name than `request.request_id` — align to it and note the change.

## Maintenance notes

- **Every new privileged write must call `audit.record`.** The source-scan test in Step 5 lists the views it guards; when plans 016 (connectors), 017 (identity/objection), 018 (period close), 019 (members/API keys) and 020 (installations) add views, they must add their classes to that list and use the `Action` strings defined in Step 2, not new spellings.
- `before`/`after` are scalar-only by design. If a future action needs to record a structured change, extend `_scrub` deliberately and add a masking test — do not pass raw serializer output through.
- Tenant deletion (not yet built) must decide what happens to the trail; `on_delete=PROTECT` makes that decision explicit rather than a cascade.
- Reviewers should check: no `raw`/`token`/credential value reaches `record()` in any instrumented view; each instrumented view records exactly once (not once per loop iteration); the list endpoint filters by `request.tenant` and never by a caller-supplied tenant id.
- Deferred to the cloud overlay behind `organizations:audit-log`: CSV/JSON export, retention/archival of audit rows, alerting on specific actions. Deferred to plan 013: populating `request_id`.
