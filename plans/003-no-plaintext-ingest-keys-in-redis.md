# Plan 003: Raw ingest keys are shown once and never stored in plaintext

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/onboarding/keys.py backend/onboarding/views.py backend/tests/test_onboarding.py web/src/views/OnboardingView.vue web/src/api/queries.ts`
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

`tenants/models.py:157-158` states the design: "Only the hash is stored. A
leaked database must not yield working keys." `onboarding/keys.py` then
writes the raw key into the default Django cache — Redis, shared with the
Celery broker and the OTLP stream buffer, running without a password in the
default compose — for 24 hours, so a reload of the setup page can re-render
the snippet. Every ingest key minted in the last day is therefore readable in
plaintext by anything that can reach Redis or copy its append-only file, a
broader blast radius than the Postgres row the hashing protects.

The product already has the right answer half-built: `IngestKeySerializer`'s
docstring says "The plaintext key is returned once, at issue, and never
again", and `current_key()` already renders the placeholder once the cached
value has aged out. After this plan the plaintext lives only in the HTTP
response that issued it and in the browser tab that received it; a reload
after that shows the placeholder with the existing "Generate key" affordance.

## Current state

- `backend/onboarding/keys.py` — issue/cache logic (61 lines, read in full).
- `backend/onboarding/views.py` — `SetupView` (`:156-177`) renders snippets
  with `keys.current_key`; `KeyView` (`:179-200`) issues/rotates via
  `keys.issue`; `IngestKeySerializer` (`:139-144`).
- `backend/tests/test_onboarding.py` — the tests that depend on re-reading the
  key across requests: `:210` `test_the_same_key_comes_back_on_a_reload`,
  `:217` `test_an_aged_out_key_is_not_silently_rotated`,
  `:231` `test_asking_for_a_new_key_revokes_the_old_one`,
  `:243` `test_a_member_cannot_rotate_the_organisations_ingest_key`.
- `web/src/views/OnboardingView.vue:72-100` — renders
  `setup.data.value.ingest_key.{value,available,label}`, a copy button when
  `available`, a "Generate key"/"Rotate key" button calling `rotate.mutate()`.
- `web/src/api/queries.ts:279-311` — `useSetup` (`refetchOnWindowFocus: false`)
  and `useRotateKey` (POSTs, then invalidates the `setup` query so the page
  refetches).

`backend/onboarding/keys.py:18-19,27-53`:

```python
LABEL_PREFIX = "onboarding:"
PLAINTEXT_TTL = 60 * 60 * 24
...
def current_key(tenant: Tenant, user) -> tuple[str, bool]:
    cached = cache.get(_cache_key(tenant, user))
    if cached:
        return cached, True
    if _active(tenant, user).exists():
        return KEY_PLACEHOLDER, False
    return issue(tenant, user), True

def issue(tenant: Tenant, user) -> str:
    for stale in _active(tenant, user):
        stale.revoked_at = timezone.now()
        stale.save(update_fields=["revoked_at"])
        ingest_keys.invalidate(stale.key_hash)
    _, raw = IngestKey.issue(tenant, label_for(user))
    cache.set(_cache_key(tenant, user), raw, PLAINTEXT_TTL)
    return raw
```

`backend/onboarding/views.py:139-140,193-198`:

```python
class IngestKeySerializer(serializers.Serializer):
    """The plaintext key is returned once, at issue, and never again."""
...
        raw = keys.issue(request.tenant, request.user)
        return Response(
            {"value": raw, "available": True, "label": keys.label_for(request.user)},
```

The SPA's rotate flow today: `useRotateKey.onSuccess` invalidates `setup`,
the page refetches `GET onboarding/setup`, and the new key appears because
`current_key` reads it back from the cache. Without the cache, the refetch
would show the placeholder and the freshly minted key would be lost — so the
SPA must keep the value from the POST response (Step 3).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Backend tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_onboarding.py backend/tests/test_onboarding_dsh.py backend/tests/test_onboarding_reasonix.py -q` | all pass |
| Web checks | `make web-check` | lint, vitest, vue-tsc, build all pass |
| Full gate | `make check` | exit 0 |

## Scope

**In scope**:
- `backend/onboarding/keys.py`
- `backend/onboarding/views.py` (only `SetupView`/`KeyView` behaviour and serializer docstrings if needed)
- `backend/tests/test_onboarding.py`
- `web/src/views/OnboardingView.vue`
- `web/src/api/queries.ts` (`useRotateKey` only)

**Out of scope**:
- `tenants/models.py` `IngestKey` — hashing is already right.
- `backend/onboarding/agents/*` — snippets already render `KEY_PLACEHOLDER` correctly when `available` is false.
- Redis authentication — plan 002's follow-up.
- `schema.yaml` — response shapes do not change; if `make schema` shows a diff, STOP.

## Git workflow

- Branch: `advisor/003-no-plaintext-ingest-keys`
- Two commits: `fix(onboarding): stop caching raw ingest keys` then `feat(web): keep the freshly issued key in memory`
- No attribution trailers. Do NOT push unless instructed.

## Steps

### Step 1: Decide the cache's fate (read-only)

Two acceptable designs. Choose **A** unless a STOP condition applies.

- **A — no plaintext cache at all.** `issue()` returns the raw key and stores
  nothing; `current_key()` returns `(KEY_PLACEHOLDER, False)` whenever an
  active key exists, and issues one only on the very first visit (a fresh
  tenant with no key yet). The SPA holds the value from the response.
- **B — short, session-scoped cache.** Keep the cache but with
  `PLAINTEXT_TTL = 5 * 60` and a key that includes `request.session.session_key`
  so another session (or Redis reader without the session id) cannot address
  it. Weaker; use only if the product owner insists on reload-survival.

**Verify**: nothing to run; record the choice in the commit message.

### Step 2: Backend (design A)

In `backend/onboarding/keys.py`:
- Delete `PLAINTEXT_TTL`, `_cache_key`, the `cache` import and both cache
  calls.
- `current_key()` becomes: if an active key exists → `(KEY_PLACEHOLDER, False)`;
  else → `(issue(tenant, user), True)`.
- Rewrite the module docstring: only the hash is stored anywhere; the
  plaintext exists in exactly one HTTP response; a reload shows the
  placeholder, and "Generate key" mints a replacement (which revokes the old
  one, so the developer's already-configured machine keeps working only until
  they rotate — say this).

In `backend/onboarding/views.py` `SetupView.get`, nothing changes
structurally: on the first visit `current_key` still issues and the response
carries the value. Confirm `KeyView.post` returns the raw value (it does,
`:195-197`).

Update tests in `backend/tests/test_onboarding.py`:
- `test_the_same_key_comes_back_on_a_reload` (`:210`) → rename to
  `test_a_reload_after_issue_shows_the_placeholder_not_the_key` and assert the
  second payload has `available is False` and `value == KEY_PLACEHOLDER`,
  and that `IngestKey.objects.filter(tenant=tenant_a, revoked_at__isnull=True).count() == 1`
  (no silent rotation).
- `test_an_aged_out_key_is_not_silently_rotated` (`:217`) → it currently
  expires the cache by hand; simplify to the same assertion as above (the
  cache no longer exists) or delete it if it becomes a duplicate — keep one
  test that pins "existing key + reload → placeholder, no new row".
- `test_asking_for_a_new_key_revokes_the_old_one` (`:231`) and
  `test_a_member_cannot_rotate...` (`:243`) — read them; they take `first`
  from the setup payload and then POST. They should keep passing unchanged;
  if they compare a *reloaded* setup value to the POST value, change them to
  compare the POST response's `value` instead.
- Add `test_the_plaintext_key_is_not_written_to_the_cache(as_member, settings)`:
  clear `django.core.cache.cache`, hit setup once, then assert no cache key
  contains the raw value (`cache.keys("*")` is backend-specific — the test
  settings use LocMem (`config/settings/test.py`), so iterate
  `cache._cache` items, or simply assert `cache.get(f"onboarding_key:{tenant.pk}:{user.pk}") is None`
  and that `grep` in Step 5 finds no `cache.set` in `keys.py`).

**Verify**: backend test command → all pass, including the new/renamed tests.

### Step 3: SPA keeps the issued value

In `web/src/api/queries.ts` `useRotateKey`: keep the mutation, but in
`onSuccess(data)` write the returned `{value, available, label}` into the
`setup` query's cached data via `client.setQueryData(['setup', slug], old => ({...old, ingest_key: data}))`
instead of invalidating (invalidation would refetch and show the
placeholder). Type `data` with the existing `IngestKey`-shaped type from
`web/src/api/types.ts` (find the `SetupResponse['ingest_key']` type).

In `web/src/views/OnboardingView.vue`:
- Where `!setup.data.value.ingest_key.available` (`:88`), the existing copy
  explains a key exists but is not shown; extend it: "Keys are shown once.
  Generate a new one if you no longer have it — that revokes the current key."
- The `rotate-note` (`:100`) should say the new key is shown until the page is
  left. Keep the `refetchOnWindowFocus: false` on `useSetup` (already set).

Also handle the first-visit path: `GET setup` still returns the value with
`available: true` on the first call; nothing to change.

**Verify**: `make web-check` → passes. Manually (if a stack is up):
`make dev`, open `/setup?org=<slug>`, click "Generate key" → the key appears
and survives switching agent tabs; reload → placeholder.

### Step 4: Vitest for the query cache write

If `web/src/api/queries.spec.ts` (or similar) exists, add a test that
`useRotateKey.onSuccess` sets `setup` data rather than invalidating. If no
queries spec exists, add a component test in
`web/src/views/OnboardingView.spec.ts` following the pattern of
`web/src/views/SettingsView.spec.ts`: mock the POST, click the button, assert
the rendered `<code class="value">` shows the mocked value.

**Verify**: `cd web && pnpm vitest run` → passes with the new test.

### Step 5: Full gate

**Verify**: `make check` → exit 0; `grep -n "cache" backend/onboarding/keys.py` → no matches (design A).

## Test plan

- Backend: renamed/added tests in `backend/tests/test_onboarding.py` as in
  Step 2, modelled on the existing fixtures `as_member`, `as_admin`,
  `setup_payload`.
- Web: one vitest as in Step 4, modelled on `SettingsView.spec.ts`.
- Verification: the backend test command and `make web-check`.

## Done criteria

- [ ] `grep -n "cache" backend/onboarding/keys.py` returns nothing (design A) — or, for design B, `PLAINTEXT_TTL` ≤ 300 and the cache key includes the session key
- [ ] Backend onboarding tests pass, including a test that reload shows the placeholder without rotating
- [ ] `make web-check` passes with the new test
- [ ] `make schema` produces no diff
- [ ] `git status` shows only in-scope files
- [ ] `plans/README.md` status row updated

## STOP conditions

- `backend/onboarding/keys.py` no longer matches the excerpt.
- `make schema` shows a diff other than the known unrelated `- ht` locale hunk — the response shape was not supposed to change.
- The SPA has a second consumer of `ingest_key.value` beyond `OnboardingView.vue` (`grep -rn "ingest_key" web/src`) that this plan did not anticipate.
- The product owner requires reload-survival of the plaintext (design B) **and** the session key is not available to the view (check `request.session.session_key` is set for authenticated users).

## Maintenance notes

- Anything that renders an ingest key must take it from an issue response,
  never from storage; if a CLI `make claude` path reads the key back (see
  `scripts/claude-local.py` and `local_setup`), confirm it uses `keys.issue`
  directly — it does not go through the cache today, but verify before
  merging.
- Reviewer: check the "Generate key revokes the old one" wording reaches the
  UI; a developer who rotates by accident loses telemetry from a configured
  machine.
- Deferred: Redis `requirepass`/TLS in the deployment defaults (plan 002
  follow-up).
