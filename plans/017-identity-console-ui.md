# Plan 017: The identity console has a screen, and a developer's reporting objection can be recorded without Django admin

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/identity/views.py backend/identity/urls.py backend/tenants/views.py backend/tenants/urls.py backend/tenants/models.py backend/onboarding/root_urls.py backend/onboarding/views.py web/src/api/queries.ts web/src/api/types.ts web/src/router/index.ts web/src/components/shell/AppShell.vue web/src/views/DevelopersView.vue schema.yaml`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P2
- **Effort**: M
- **Risk**: LOW — read plus two narrow, already admin-gated mutations on the backend; the new `reporting` endpoints write one boolean.
- **Depends on**: plans/010-identity-confirm-refuses-a-foreign-link.md (if present — it changes `identity.confirm()` to raise on a conflicting existing link; the UI built here must render that error). If plan 010 is not in the index, proceed and render generic 4xx errors.
- **Category**: direction
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`backend/identity/views.py` is a finished, admin-gated console: the queue of
accounts the resolution ladder could not place (with the ladder's evidence and
its proposal), confirm, unlink, and the verified-domains list that widens what
the local-part rung may infer. Its module docstring says why it exists: *"A
weak rung proposes, a human confirms" was the design. There has never been
anywhere for the human to do it.* The endpoints landed; no SPA view, query or
nav entry ever did, so the queue is reachable only with curl.

This is the one lever an operator has on attribution coverage — every
unresolved account is spend sitting in `__unallocated__`, and coverage is the
number the README leads with. The same screen is the natural home for
`Developer.excluded_from_reporting`, the flag set when someone exercises a
GDPR objection, which today can only be flipped in Django admin.

## Current state

- `backend/identity/urls.py:12-29` — five routes under `/api/v1/orgs/{slug}/identity/`:

```python
    path("unresolved", views.UnresolvedListView.as_view(), name="identity-unresolved"),
    path("unresolved/<int:account_id>/confirm", views.ConfirmView.as_view(), name="identity-confirm"),
    path("accounts/<int:account_id>/link", views.UnlinkView.as_view(), name="identity-unlink"),
    path("domains", views.DomainListView.as_view(), name="identity-domains"),
    path("domains/<int:domain_id>", views.DomainDetailView.as_view(), name="identity-domain-detail"),
```

- `backend/identity/views.py` — all views use
  `permission_classes = [HasTenantAccess, IsTenantAdmin]`. Shapes:
  - `GET unresolved` → `{"results": [UnresolvedSerializer...], "page_size": 200, "total": n}`; each row has `account_id, kind, value, source, full_name, first_seen_at, last_seen_at, attempts, evidence (JSON), proposal: {user: {id, name, primary_email}, method, confidence} | null` (`views.py:47-84`).
  - `POST unresolved/{account_id}/confirm` body `{user_id?: int}` → 200 `{account_id, user: {...}, method, confirmed}`; 400 `{"detail": "This account has no proposal, so a user_id is required."}`; 404 for unknown/foreign ids (`views.py:118-166`).
  - `DELETE accounts/{account_id}/link` → 204 / 404 (`views.py:169-189`).
  - `GET domains` → `{"results": [{id, domain, verified_at, is_verified}]}`; `POST domains` `{domain}` → 201/200; `DELETE domains/{id}` → 204/404 (`views.py:192-244`).
- `backend/tenants/models.py:207-212`:

```python
    # Set when a developer exercises an objection/erasure right. Their facts are
    # retained in aggregate but never surfaced individually.
    excluded_from_reporting = models.BooleanField(default=False)
```

  Read by `backend/analytics/queries.py:391-423`; written only via
  `backend/tenants/admin.py:58-60`.
- `backend/tenants/urls.py` — `members/invite`, `policy` only. `PolicyView`
  (`tenants/views.py:212-249`) is the exemplar for a method-split permission
  view; `CanChangePolicy` shows how owner-vs-admin is decided.
- `backend/onboarding/root_urls.py` — `/api/v1/me` (`MeView`, `onboarding/views.py:210-248`)
  returns `user, memberships, active_tenant, role, policy, capabilities, features`.
  There is no endpoint yet that resolves the caller to their `Developer` row;
  `analytics.queries.Scope.self_developer_id` (see `analytics/queries.py:~98-112`)
  is how the analytics layer does it — read it and reuse the same resolution.
- SPA: `web/src/components/shell/AppShell.vue:13-23` `NAV` array (nav is a
  flat list, no role gating today); `web/src/stores/session.ts:23-32` exposes
  `role` and a computed at `:29` that is true for owner/admin/team_lead
  (read its name); `web/src/router/index.ts` routes; `web/src/api/queries.ts`
  (`orgPath`, `useDataPolicy`/`useUpdateDataPolicy` as the query+mutation
  exemplar); `web/src/views/DevelopersView.vue` renders developer rows (the
  place to add an "excluded" indicator/toggle); `web/src/views/SessionDetailView.vue`
  and `web/src/components/SessionList.vue` (+ `.spec.ts`) are recent exemplars
  for a table view with `AppPanel`/`StateBlock`/`MetricValue`.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Backend tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_reporting_objection.py backend/tests/test_tenant_isolation.py -q` | all pass |
| Full backend | `make test` | green |
| Lint | `make lint` | All checks passed! |
| Schema | `make schema` | diff limited to the two new paths |
| Web | `make web-check` | green |
| Everything | `make check` | green |

## Scope

**In scope**:
- `backend/tenants/views.py`, `backend/tenants/urls.py` (two new endpoints), `backend/tenants/serializers.py` if one exists (else define serializers in views as the file already does)
- `backend/tests/test_reporting_objection.py` (create)
- `schema.yaml` (regenerated)
- `web/src/api/types.ts`, `web/src/api/queries.ts`, `web/src/router/index.ts`, `web/src/components/shell/AppShell.vue`
- `web/src/views/IdentityView.vue` (create), `web/src/views/IdentityView.spec.ts` (create)
- `web/src/views/DevelopersView.vue` (excluded indicator + owner/admin toggle)

**Out of scope**:
- `backend/identity/*` — the endpoints are finished. If a shape needs changing, STOP.
- `backend/identity/resolution.py` — plan 010 territory.
- Any change to `Scope` or suppression logic in `analytics/queries.py`.

## Git workflow

- Branch: `advisor/017-identity-console-ui`
- Subjects e.g. `feat(web): identity console screen`, `feat(tenants): reporting objection endpoints`
- No AI attribution trailers. Do not push unless instructed.

## Steps

### Step 1: Reporting objection endpoints (backend)

In `backend/tenants/views.py` add:

- `DeveloperReportingView` — `PATCH /settings/developers/<int:developer_id>/reporting`,
  body `{"excluded_from_reporting": bool}`, permissions
  `[HasTenantAccess, IsTenantAdmin]` (placing/unplacing a person from
  individual reporting is administering the product; widening *policy* stays
  owner-only, and this narrows for one person). 404 for a developer not in
  `request.tenant`. Response `{id, display_name, excluded_from_reporting}`.
- `MyReportingView` — `PATCH /settings/me/reporting`, `[HasTenantAccess]`,
  same body; resolves the caller's `Developer` the way
  `Scope.self_developer_id` does (import and reuse the helper; if it is a
  property on `Scope`, construct a `Scope` the way `TenantScopedView.window()`
  does). 404 when the caller has no linked developer (the GDPR carve-out has
  nothing to act on). Setting `True` is always allowed; setting `False`
  (withdrawing the objection) is also the person's own right — allow both.
- Both call `scoping.invalidate(request.tenant.pk)` only if scoping caches
  developers (check `vcs/scoping.py`; if it does not, skip) and, more
  importantly, invalidate any analytics cache keyed on excluded developers —
  grep `excluded_from_reporting` in `analytics/queries.py:388-426` to see if a
  cache is involved; if not, nothing to do.

Register in `backend/tenants/urls.py`:

```python
    path("developers/<int:developer_id>/reporting", views.DeveloperReportingView.as_view(), name="developer-reporting"),
    path("me/reporting", views.MyReportingView.as_view(), name="my-reporting"),
```

**Verify**: `make lint` → All checks passed!

### Step 2: Backend tests — `backend/tests/test_reporting_objection.py`

Fixtures from `backend/tests/conftest.py` (`make_tenant`, `make_user`,
`make_member`, `tenant_a`, `tenant_b`, `user_b`); create a `Developer` and link
it to the login user the way `test_self_access_carveout.py` does (read that
file — it is the exemplar for "a login account linked to its measured
developer").

Cases:
1. admin sets `excluded_from_reporting=True` on a developer → 200, DB updated.
2. plain member → 403 on the developer endpoint.
3. a developer sets their own → 200; a user with no linked developer → 404.
4. foreign tenant (member of B addressing A's developer id) → 404.
5. after exclusion, `GET /orgs/{slug}/developers` no longer names the person
   (reuse the assertion style from `test_self_access_carveout.py` or
   `test_role_sweep.py`; if this requires ClickHouse, mark `clickhouse` and
   reuse the harness, else assert via the query-layer function directly).

**Verify**: pytest command above → all pass; the isolation sweep lists `developer-reporting` and `my-reporting`.

### Step 3: Schema

`make schema`; keep only the two new paths (revert an unrelated `- ht` hunk if it appears).

### Step 4: SPA types and queries

`web/src/api/types.ts`: `UnresolvedIdentity`, `IdentityProposal`, `UnresolvedListResponse {results, page_size, total}`, `ConfirmResponse`, `VerifiedDomain`, `DomainListResponse`, `ReportingPatch {excluded_from_reporting: boolean}`.

`web/src/api/queries.ts`:
- `useUnresolved(slug)` → GET `identity/unresolved`
- `useConfirmIdentity(slug)` → POST `identity/unresolved/{accountId}/confirm` with `{user_id?}`; on success invalidate `['unresolved', slug]` and `['developers', ...]`
- `useUnlinkAccount(slug)` → DELETE `identity/accounts/{accountId}/link`
- `useDomains(slug)`, `useAddDomain(slug)`, `useRemoveDomain(slug)`
- `useSetDeveloperReporting(slug)` → PATCH `settings/developers/{id}/reporting`
- `useSetMyReporting(slug)` → PATCH `settings/me/reporting`

Model each on `useDataPolicy`/`useUpdateDataPolicy`.

**Verify**: `cd web && npx vue-tsc --noEmit` (or `make web-build`) → no type errors.

### Step 5: `IdentityView.vue`

Route `/identity` (`name: 'identity'`) in `web/src/router/index.ts`; nav entry
`{ name: 'identity', label: 'Identity' }` in `AppShell.vue` NAV, placed after
`developers`. Gate visibility: render the nav item only when
`session.role` is `owner` or `admin` (the endpoints are `IsTenantAdmin`; a
team lead would get 403). Add the same guard inside the view (render a
`StateBlock` "Admins only" state) so a pasted link degrades honestly.

Layout (reuse `PageHeader`, `AppPanel`, `StateBlock`, `AppButton`):
- **Unresolved queue** panel: table of `results` — identifier (`kind: value`,
  `full_name`), `source`, first/last seen (`formatTimestamp`), `attempts`, an
  expandable "evidence" cell rendering the JSON compactly, the proposal
  (person name/email, `method`, `confidence` as a plain number — the backend
  comment insists on the raw figure), and actions: **Confirm proposal**
  (POST with no body) / **Choose person…** (a small select of developers from
  `useDevelopers`-equivalent list — if no such list exists, an input for a
  user id with a hint; keep it minimal) / after linking, **Unlink** (DELETE).
  Show `total` vs page size ("showing 200 of 431").
  Error rendering: a 400 with `detail` shows the detail; a 409 (plan 010's
  conflict) shows "Already linked to <other person> by <method>; unlink first".
- **Verified domains** panel: list with `is_verified` badge, add form, remove
  button; note beside the form quoting the backend: adding does not verify.
- Empty states via `StateBlock`.

**Verify**: `make web-check` → green.

### Step 6: Developers page objection toggle

In `web/src/views/DevelopersView.vue`, where a developer row is rendered, add
an "Excluded from individual reporting" indicator when the row carries the flag
(check whether the developers list response already includes it; if not, add
it to the backend serializer for that list — a one-field, read-only addition in
`analytics/views.py`/`serializers.py`, and record it in the plan's actual
diff). For owner/admin, a toggle calling `useSetDeveloperReporting`. For the
signed-in person's own row (compare against `/me` user id via the developer
link if exposed; otherwise omit), a "Object to individual reporting" control
calling `useSetMyReporting`.

**Verify**: `make web-check` → green; `IdentityView.spec.ts` renders a queue row and calls confirm.

### Step 7: Gate

**Verify**: `make check` → green.

## Test plan

- Backend: `test_reporting_objection.py` (5 cases). Isolation sweep picks up the two new routes automatically.
- Web: `IdentityView.spec.ts` — renders rows from a mocked query, confirm button triggers mutation, 409 renders the conflict message; pattern `web/src/components/SessionList.spec.ts` / `web/src/views/SettingsView.spec.ts`.

## Done criteria

- [ ] `make check` exits 0
- [ ] `grep -n "identity" web/src/router/index.ts web/src/components/shell/AppShell.vue` shows the route and nav entry
- [ ] `schema.yaml` contains `/settings/developers/{developer_id}/reporting` and `/settings/me/reporting`
- [ ] `... pytest backend/tests/test_reporting_objection.py -q` → 5 passed
- [ ] No files outside the in-scope list are modified
- [ ] `plans/README.md` status row updated

## STOP conditions

- The identity response shapes differ from those quoted from `identity/views.py`.
- `Scope.self_developer_id` does not exist or resolves differently from what `test_self_access_carveout.py` assumes.
- The developers list serializer cannot expose `excluded_from_reporting` without touching suppression logic.
- Plan 010's conflict signalling is something other than a 4xx with a `detail` field (adapt the message only).

## Maintenance notes

- Plan 024 (audit trail) must record confirm/unlink/domain changes and reporting objections — these are exactly the privileged actions a works council asks about.
- When SCIM/SSO (cloud overlay) provisions users, the queue shrinks; the view should keep working with `total == 0`.
- Reviewer: confirm the nav gate is cosmetic and the backend permission is the control; confirm `confidence` is rendered unrounded.
