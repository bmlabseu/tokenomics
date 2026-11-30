# Plan 019: Owners manage members, roles, invitations and read API keys through the product, and people can sign up or accept an invitation in the SPA

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/tenants/ backend/accounts/ backend/onboarding/ backend/tests/test_members_api.py backend/tests/test_read_api_keys.py web/src/router/index.ts web/src/views/LoginView.vue web/src/views/SettingsView.vue web/src/api/queries.ts web/src/api/types.ts schema.yaml`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: L
- **Risk**: MED — role mutation is where privilege escalation lives; the existing `CanInviteRole` rule must be reused, not re-derived, and a "last owner" invariant added.
- **Depends on**: none (plan 001 — hook 401 — and plan 015 — allauth routes — are unrelated but touch `accounts/`; coordinate branches)
- **Category**: direction / security
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`backend/tenants/urls.py` exposes two settings endpoints — `members/invite`
and `policy` — and its own docstring says listing, revoking and role changes
are "the next slice". `accounts/invites.py` already implements `revoke()` and
`pending_for()`; nothing routes them. There is no endpoint to list members,
change a role or remove one, so an owner cannot offboard a departing employee
without `manage.py shell`. The SPA has a `/login` route only: `POST /auth/signup`
and `POST /invitations/accept` exist and are tested, but no screen calls them,
so every invitation email links to `/accept-invite?token=…` — a route that does
not exist. `ReadApiKey` (the BI credential) can be minted only from Django
admin, has no expiry, and a revoke takes up to five minutes to bite because of
a positive auth cache with no invalidation.

For a hosted product this is acquisition (self-serve signup), retention
(joining a colleague's org) and security review (offboarding, key revocation)
in one plan.

## Current state

- `backend/tenants/urls.py:7-10`:

```python
urlpatterns = [
    path("members/invite", views.InviteMemberView.as_view(), name="members-invite"),
    path("policy", views.PolicyView.as_view(), name="policy"),
]
```

- `backend/tenants/views.py:23-43` — the escalation rule to reuse:

```python
_OWNER_GATED_ROLES = {Role.OWNER, Role.ADMIN}

class CanInviteRole(BasePermission):
    """Refines IsTenantAdmin: inviting as owner or admin requires being one."""
    message = "Only an owner can invite someone as owner or admin."
    def has_permission(self, request, view) -> bool:
        role = (request.data or {}).get("role") or Role.MEMBER
        membership = getattr(request, "membership", None)
        if membership is None:
            return False
        if role in _OWNER_GATED_ROLES:
            return membership.role == Role.OWNER
        return True
```

  `InviteMemberView` (`:56-79`) uses `[HasTenantAccess, IsTenantAdmin, CanInviteRole]`, `throttle_scope = "settings_write"`, and `_send_invitation_email` (`:82-91`) links to `{PUBLIC_BASE_URL}/accept-invite?token=...`.
- `backend/accounts/invites.py:152-161`:

```python
def revoke(invitation: Invitation) -> None:
    Invitation.objects.filter(pk=invitation.pk, accepted_at__isnull=True).update(revoked_at=timezone.now())

def pending_for(tenant: Tenant):
    now = timezone.now()
    return Invitation.objects.filter(tenant=tenant, accepted_at__isnull=True, revoked_at__isnull=True, expires_at__gt=now)
```

  `accept_invitation` (`:123-149`) enforces email match, single use, and "joining must never demote".
- `backend/accounts/models.py:89-97` `Role` = OWNER, ADMIN, TEAM_LEAD, MEMBER, BILLING; `:106-127` `Membership(user, tenant, role, team, source, created_at)` with `Source` INVITE/OIDC/SAML/SCIM/SIGNUP/MANUAL and `UniqueConstraint(user, tenant)`.
- `backend/accounts/models.py:209-249` `ReadApiKey`: `PREFIX = "al_read_"`, `tenant, created_by, label, prefix, key_hash, created_at, last_used_at, revoked_at`; `issue(tenant, label, created_by) -> (key, raw)`; `is_active`. No `expires_at`.
- `backend/accounts/authentication.py:45-88` `ReadApiKeyAuthentication`: caches `read_key:{digest}` → `(tenant_id, key_id)` for `POSITIVE_TTL` (read the constant near the top of the file) with no invalidation on revoke; negative results cached `NEGATIVE_TTL`.
- `backend/accounts/urls.py` — `realm`, `login`, `logout`, `signup`, `verify-email`. `SignupView` (`accounts/views.py:169-214+`) creates the account + first organisation via `tenants.provisioning.provision` and logs in; 409 on an existing address.
- `backend/onboarding/root_urls.py` — `POST /api/v1/invitations/accept` (`AcceptInvitationView`, `onboarding/views.py:251-275`): body `{token}`, 201 `{tenant, role}`, 400 on invalid.
- `backend/onboarding/views.py:210-248` `MeView` — the SPA bootstrap (`memberships`, `role`, `capabilities`, `features`).
- Tests to model on: `backend/tests/test_onboarding_invites.py` (invite create/accept/expiry/revoke cases via `client`), `test_role_sweep.py` (`ROLES` list, per-role parametrisation), `test_signup.py`, `test_tenant_isolation.py`.
- SPA: `web/src/router/index.ts` (public routes carry `meta: { public: true, chrome: false }`, guard redirects unauthenticated users to `login` with `next`); `web/src/views/LoginView.vue` (identifier-first flow; note its header comment is stale — it says `/realm` and `/login` are unrouted, they are routed at `accounts/urls.py`); `web/src/views/SettingsView.vue` (`AppPanel` layout, `isOwner`); `web/src/stores/session.ts` (`role`, memberships, `load()`).
- `web/src/api/types.ts` — check for an existing `Role` type (the session store imports one).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_members_api.py backend/tests/test_read_api_keys.py backend/tests/test_onboarding_invites.py backend/tests/test_tenant_isolation.py backend/tests/test_role_sweep.py -q` | all pass |
| Migrations | `cd backend && DATABASE_URL=... ../.venv/bin/python manage.py makemigrations accounts --check --dry-run` | "No changes detected" after Step 4's migration is created |
| Full | `make test`, `make lint`, `make schema`, `make web-check`, `make check` | green |

## Scope

**In scope**:
- `backend/tenants/views.py`, `backend/tenants/urls.py` (members, invitations, api-keys endpoints)
- `backend/accounts/models.py` (`ReadApiKey.expires_at` + `revoke()`), new migration `backend/accounts/migrations/00XX_readapikey_expires_at.py`
- `backend/accounts/authentication.py` (expiry check + `invalidate(digest)`)
- `backend/tests/test_members_api.py`, `backend/tests/test_read_api_keys.py` (create)
- `schema.yaml`
- `web/src/router/index.ts`, `web/src/views/SignupView.vue` (create), `web/src/views/AcceptInviteView.vue` (create), `web/src/views/SettingsView.vue` (Members + API keys panels), `web/src/views/LoginView.vue` (stale header comment + "Create an organisation" link only), `web/src/api/types.ts`, `web/src/api/queries.ts`, specs

**Out of scope**:
- `accounts/invites.py`, `accounts/views.py` (signup/login logic), `tenants/provisioning.py` — reuse, do not modify.
- Session revocation / idle timeout (SEC-11) — note as a follow-up; removing a membership must at least log the person out of that tenant on next request (the membership check in `HasTenantAccess` does that naturally).
- SSO/SCIM provisioning (cloud overlay).

## Git workflow

- Branch: `advisor/019-member-management`
- Subjects e.g. `feat(tenants): members list, role change and removal`, `feat(accounts): read API keys expire and revoke immediately`, `feat(web): signup and invitation acceptance`
- No AI attribution trailers; do not push unless instructed.

## Steps

### Step 1: Members endpoints (backend)

In `backend/tenants/views.py`:

- `MemberSerializer`: `id` (membership pk), `user: {id, email, display_name}`, `role`, `team` (id/name or null), `source`, `created_at`.
- `GET settings/members` (`[HasTenantAccess]` — any member may see who is in their organisation; it is not analytics data) → `{"members": [...]}` ordered by role rank then email.
- `PATCH settings/members/<int:membership_id>` (`[HasTenantAccess, IsTenantAdmin, CanChangeRole]`) body `{"role": ..., "team": id|null}`. `CanChangeRole` reuses `CanInviteRole`'s logic for the *target* role **and** for the *current* role of the membership being changed (an admin may not demote an owner; only an owner may touch owner/admin rows). Implement as a permission class that calls the same `_OWNER_GATED_ROLES` check for both roles — extract the rule into a function `owner_gated(role) -> bool` so `CanInviteRole` and `CanChangeRole` share it. Invariants: 400 when the change would leave zero owners; 400 when a user changes their own role (self-demotion must be a deliberate second-owner action). `team` required when role is `team_lead`, must belong to the tenant.
- `DELETE settings/members/<int:membership_id>` (`[HasTenantAccess, IsTenantAdmin, CanChangeRole]` evaluated against the target's current role): 204; 400 if it would remove the last owner; 400 for self-removal; 404 for a membership in another tenant.
- `GET settings/members/invitations` (`[HasTenantAccess, IsTenantAdmin]`) → `pending_for(tenant)` serialised without the token (`id, email, role, invited_by, created_at, expires_at`).
- `DELETE settings/members/invitations/<int:invitation_id>` (`[HasTenantAccess, IsTenantAdmin]`) → `invites.revoke(...)`, 204; 404 if not pending in this tenant.

Routes in `tenants/urls.py` (declare `members/invitations` before `members/<int:...>`).

**Verify**: `make lint`.

### Step 2: Members tests — `backend/tests/test_members_api.py`

Use `make_tenant`, `make_user`, `make_member` and the client login pattern
from `test_onboarding_invites.py:158-230` (`admin_member`, `owner`,
`plain_member` fixtures there are the exemplar — replicate locally).

Cases:
1. member lists members (200) and cannot PATCH/DELETE (403).
2. admin promotes member→team_lead with a team (200); admin→admin promotion → 403 (`CanChangeRole`); admin demoting an owner → 403.
3. owner promotes to admin (200); owner demotes the only other owner → 200; owner demotes *self* → 400; last owner demotion → 400.
4. admin removes a member (204); removing the last owner → 400; removing self → 400.
5. invitations: admin lists pending; revoke → 204; accepting a revoked token → 400 (`InvitationInvalid`).
6. foreign tenant on every mutating route → 404 (`user_b` against `tenant_a`).

**Verify**: pytest → all pass.

### Step 3: Read API keys — model, auth, endpoints

- `accounts/models.py` `ReadApiKey`: add `expires_at = models.DateTimeField(null=True, blank=True)`; `is_active` becomes `revoked_at is None and (expires_at is None or expires_at > now)`; add `def revoke(self)` setting `revoked_at` and calling `authentication.invalidate(self.key_hash)` (import inside the method to avoid a cycle). Migration via `makemigrations accounts`.
- `accounts/authentication.py`: add `def invalidate(digest: str) -> None: cache.delete(f"read_key:{digest}")`; in `authenticate`, the DB lookup must also filter `Q(expires_at__isnull=True) | Q(expires_at__gt=now)`, and the cached tuple should include `expires_at` (or cache only until `expires_at`) so an expired key stops working within `POSITIVE_TTL` at worst — document the bound in a comment. Lower `POSITIVE_TTL` to 60 s if it is larger (check the constant), matching the ingest-key cache the file's docstring compares itself to.
- `tenants/views.py`: `GET settings/api-keys` (`[HasTenantAccess, IsTenantAdmin]`) → `{keys: [{id, label, prefix, created_by, created_at, last_used_at, expires_at, revoked_at}]}` — never the hash; `POST settings/api-keys` (`[HasTenantAccess, IsTenantOwner]`, `throttle_scope="settings_write"`) body `{label, expires_in_days?}` → 201 `{key: {...}, raw: "<shown once>"}`; `DELETE settings/api-keys/<int:key_id>` (owner) → `revoke()`, 204. Gate the whole surface on `features.has("organizations:api-keys", request.tenant)` (`backend/features/__init__.py`) → 404 when off, so the flag actually means something.

**Verify**: `manage.py makemigrations accounts --check --dry-run` → No changes detected (after creating the migration); `make lint`.

### Step 4: Read API key tests — `backend/tests/test_read_api_keys.py`

1. owner issues a key; the raw value appears once in the POST response and never in GET.
2. the raw key authenticates a request to `GET /orgs/{slug}/coverage` (or any read endpoint accepting `ReadApiKeyAuthentication` — grep `ReadApiKeyAuthentication` in `analytics/views.py`/settings to find where it is enabled) → 200.
3. revoke → the very next request with the same key → 401 (no 5-minute window — assert with the cache populated first).
4. an expired key (`expires_at` in the past) → 401.
5. admin cannot issue (403); member cannot list (403); foreign tenant → 404.
6. with the feature off (`settings.TOKENOMICS_FEATURES["organizations:api-keys"] = False` via the `settings` fixture) → 404.

**Verify**: pytest → all pass.

### Step 5: Schema

`make schema`; revert an unrelated `- ht` hunk if present.

### Step 6: SPA — Members and API keys panels

`types.ts`/`queries.ts`: `useMembers`, `useUpdateMember`, `useRemoveMember`,
`useInvitations`, `useRevokeInvitation`, `useApiKeys`, `useCreateApiKey`,
`useRevokeApiKey` (+ the existing invite mutation if one exists; else add
`useInviteMember` for `members/invite`).

`SettingsView.vue`: add a **Members** `AppPanel` — table (email, name, role
select for admins/owners obeying the same gating as the backend — mirror, not
control, like `policyPermissions.ts`; team select for team leads; Remove
button), an **Invite** form (email + role), a pending-invitations list with
Revoke. Add an **API keys** panel shown only when `session.hasFeature('organizations:api-keys')`:
list, Create (label + expiry) showing the raw key once in a copy box with a
"this will not be shown again" note, Revoke. Extend `SettingsView.spec.ts`:
members render; role select disabled for a plain member; raw key shown once.

**Verify**: `make web-check`.

### Step 7: SPA — signup and invitation acceptance

- `web/src/views/SignupView.vue` at `/signup` (`meta: {public: true, chrome: false}`): email, password, organisation name / "just me" shape (read `SignupSerializer` in `accounts/views.py` for the exact field names and `shape` choices); POST `auth/signup`; on 201 call `session.load()` and go to overview; render 409 as "already has an account — sign in". Link from `LoginView.vue` ("Create an organisation"). Fix the stale header comment in `LoginView.vue:9-13`.
- `web/src/views/AcceptInviteView.vue` at `/accept-invite` (matches the email link; public): read `?token=`; if not authenticated, redirect to `login` with `next` preserved (the router guard already does this for non-public routes — make this route non-public so the guard handles it, then on load POST `invitations/accept {token}`; on 201 `session.load()` and redirect to overview with `?org=<slug>`; on 400 render the `detail` (expired/revoked/mismatch). Also add a `/invite/:token` alias route that redirects to `/accept-invite?token=`.
- Specs: `SignupView.spec.ts` (submits, 409 message), `AcceptInviteView.spec.ts` (posts token, error rendering).

**Verify**: `make web-check`.

### Step 8: Gate

**Verify**: `make check` → green.

## Test plan

- `test_members_api.py` (6 groups), `test_read_api_keys.py` (6 cases); existing `test_onboarding_invites.py`, `test_role_sweep.py`, `test_tenant_isolation.py` stay green.
- Web specs for Settings, Signup, AcceptInvite.

## Done criteria

- [ ] `make check` exits 0
- [ ] `grep -n "signup\|accept-invite" web/src/router/index.ts` shows both routes
- [ ] `schema.yaml` contains `/settings/members`, `/settings/members/{membership_id}`, `/settings/members/invitations`, `/settings/api-keys`
- [ ] A new migration exists under `backend/accounts/migrations/` adding `expires_at`
- [ ] `grep -n "key_hash" backend/tenants/views.py` returns no serialised field (hash never leaves the server)
- [ ] No files outside the in-scope list are modified
- [ ] `plans/README.md` status row updated

## STOP conditions

- `CanInviteRole` or `_OWNER_GATED_ROLES` differ from the excerpt (the escalation rule moved).
- `ReadApiKeyAuthentication` is not enabled on any read endpoint (then test 2 in Step 4 has no target — report which authenticators the analytics views use).
- `SignupSerializer`'s fields differ from what `LoginView`/`SignupView.vue` can render without a product decision (e.g. a required field with no UI meaning).
- `features.has` signature differs from `has(name, tenant=None)`.

## Maintenance notes

- Plan 024 (audit trail) must record role changes, removals, invitation revocations and API-key issue/revoke.
- SEC-11 follow-up: removing a membership should also terminate that user's sessions for the tenant; today it relies on `HasTenantAccess` re-checking on each request, which is correct but leaves the Django session alive.
- When the cloud overlay's SCIM provisioning lands, memberships with `source=SCIM` should be read-only in this UI.
- Reviewer: check the "last owner" and "self" invariants are enforced server-side and that the SPA's role select is purely a mirror.
