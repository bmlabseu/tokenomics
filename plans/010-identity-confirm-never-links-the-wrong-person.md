# Plan 010: Confirming an identity never silently lands on the wrong person, and linking is race-safe

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/identity/resolution.py backend/identity/models.py backend/identity/views.py backend/tests/test_identity_ladder.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: S–M
- **Risk**: LOW — turns a silent wrong answer into an explicit one; row locks
  are scoped to one account
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`confirm()` is "the only rung that merges": an admin looks at an unresolved
account and says who it is. It calls `link(..., Method.MANUAL, confirmed=True)`.
But `link()` keeps an *existing* link whenever
`existing.confidence >= confidence`, and `MANUAL`, `VCS_COMMIT_PAIR` and
`SAML_EXTERNAL` all carry confidence `1.0`. So confirming an account that a
commit-pair rung already attached to someone else returns that *other
person's* link — and `confirm()` then deletes the `UnresolvedIdentity`
regardless and the view answers 200 with the wrong user. The admin's decision
is silently discarded, the queue row that kept the ambiguity visible is gone,
and the spend keeps landing on the wrong developer.

Separately, `link()`/`resolve()` are check-then-act with no lock: the webhook
path (`convert.pull_request` → `identity.resolve`) and the Celery sweep
(`resolve_pending`) run concurrently over the same accounts, and
`_record_unresolved` read-modify-writes `attempts`.

## Current state

- `backend/identity/models.py:22-40`:

  ```python
  class Method(models.TextChoices):
      MANUAL = "manual", "Confirmed by an admin"
      VCS_COMMIT_PAIR = "vcs_commit_pair", "VCS commit-author pairing"
      SAML_EXTERNAL = "saml_external", "SAML external identity"
      NOREPLY = "noreply", "Provider noreply address"
      EXACT_EMAIL = "exact_email", "Exact email match"
      LOCAL_PART = "local_part", "Local-part heuristic"

  CONFIDENCE = {
      Method.MANUAL: 1.0,
      Method.VCS_COMMIT_PAIR: 1.0,
      Method.SAML_EXTERNAL: 1.0,
      Method.NOREPLY: 0.9,
      Method.EXACT_EMAIL: 0.85,
      Method.LOCAL_PART: 0.4,
  }
  ```

- `backend/identity/resolution.py:326-371` — `link()`:

  ```python
  def link(account, user, method, *, confidence=None, confirmed=False, evidence=None) -> UserAccount:
      """Attach an account to a person, or keep the stronger existing link.

      An equal-or-weaker rung never overrides an existing link, and a link that
      disagrees is recorded as evidence rather than silently flipped.
      """
      confidence = CONFIDENCE[method] if confidence is None else confidence
      existing = UserAccount.objects.filter(account=account).first()

      if existing is not None:
          keeps = existing.confirmed or existing.confidence >= confidence
          if existing.user_id != user.pk and keeps:
              _record_unresolved(account, evidence={"conflict": {...}})
              return existing
          if existing.user_id == user.pk and keeps:
              return existing

      row = UserAccount.objects.update_or_create(account=account, defaults={...})[0]
      _project_to_writer(account, user, confirmed=confirmed)
      return row
  ```

- `backend/identity/resolution.py:374-392` — `resolve()`: reads `existing`,
  short-circuits if `existing.confirmed`, walks `LADDER`, calls `link(...)` or
  `_record_unresolved(...)`. No transaction.
- `backend/identity/resolution.py:400-412` — `_record_unresolved`:
  `row, _ = UnresolvedIdentity.objects.get_or_create(account=account); row.attempts += 1; ...; row.save()`.
- `backend/identity/resolution.py:415-428` — `confirm()`:

  ```python
  def confirm(unresolved: UnresolvedIdentity, user: User | None = None) -> UserAccount:
      """Apply a proposal, or an admin's own choice. This is the only rung that merges."""
      target = user or unresolved.proposed_user
      if target is None:
          raise ValueError("nothing to confirm")
      link_row = link(unresolved.account, target, Method.MANUAL, confirmed=True,
                      evidence={"from_proposal": unresolved.proposed_method or None})
      unresolved.delete()
      return link_row
  ```

- `backend/identity/resolution.py:443` — `record_pair` is `@transaction.atomic`
  (the pattern to follow).
- `backend/identity/views.py:113-165` — `ConfirmView.post` is `@transaction.atomic`,
  resolves `unresolved = _unresolved_or_404(request.tenant, account_id)`, scopes
  `user` to the tenant, calls `api.confirm(unresolved, user)`, catches
  `ValueError` → 400, else 200 with `{account_id, user, method, confidence, confirmed}`.
  `identity.api` re-exports `resolution.confirm` (check `backend/identity/api.py`).
- `backend/identity/writeback.py` — `project(account, developer, *, confirmed=False)`,
  `retract(account)`; `link()` calls `_project_to_writer` after writing.
- `backend/tests/test_identity_ladder.py` — fixture `tenant(make_tenant)`,
  `VERIFIED_AT`, helpers via `resolution.ensure_account(tenant, kind=Account.Kind.EMAIL, value=...)`,
  `User.objects.create(tenant=tenant, primary_email=...)`, `VerifiedDomain.objects.create(...)`.
  `test_confirming_a_proposal_is_the_only_thing_that_merges` (line 242) covers
  the happy path only. `grep -rn "conflict" backend/tests` returns nothing.
- `pytest.mark.django_db(transaction=True)` is used in
  `backend/tests/agent_e2e/test_dsh_container.py:40-53` — the pattern for a
  test that needs real commits (threads see each other's rows).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up && make migrate` | exit 0 |
| Ladder tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_identity_ladder.py -q` | all pass |
| Identity views | same env, `.venv/bin/pytest backend/tests -q -k "identity or unresolved or confirm"` | all pass |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` |

## Scope

**In scope**:
- `backend/identity/resolution.py` — `link`, `resolve`, `_record_unresolved`, `confirm`
- `backend/identity/views.py` — `ConfirmView.post` maps the new conflict error to 409
- `backend/tests/test_identity_ladder.py` — new tests
- (if it exists) the identity views test file — one new 409 test; find it with
  `grep -rln "ConfirmView\|unresolved/" backend/tests`

**Out of scope**:
- `CONFIDENCE` values — equal confidences for the three strong rungs are a
  design choice; the bug is that `confirm` does not *notice* a tie.
- `backend/identity/writeback.py`, `plans.py`, `teams.py`.
- Django admin.

## Git workflow

- Branch: `advisor/010-identity-confirm-never-links-the-wrong-person`
- Commits: `fix(identity): confirm refuses a conflicting link instead of returning it`,
  `fix(identity): link and resolve take a row lock on the account`
- No AI attribution trailers. Do not push unless instructed.

## Steps

### Step 1: Failing test — confirm against a conflicting strong link

Append to `backend/tests/test_identity_ladder.py`:

```python
def test_confirming_against_a_conflicting_strong_link_is_refused(tenant):
    """MANUAL and VCS_COMMIT_PAIR share confidence 1.0. Confirming an account
    that a commit pair already placed on someone else must not answer with
    that someone else's link, and must not throw away the queue row."""
    alice = User.objects.create(tenant=tenant, primary_email="alice@acme.example")
    bob = User.objects.create(tenant=tenant, primary_email="bob@acme.example")
    account = resolution.ensure_account(tenant, kind=Account.Kind.EMAIL, value="dev@acme.corp")
    resolution.link(account, alice, Method.VCS_COMMIT_PAIR)
    unresolved = UnresolvedIdentity.objects.create(account=account)

    with pytest.raises(resolution.LinkConflict) as excinfo:
        resolution.confirm(unresolved, bob)

    assert excinfo.value.kept_user_id == alice.pk
    assert UserAccount.objects.get(account=account).user_id == alice.pk
    assert UnresolvedIdentity.objects.filter(account=account).exists()
```

Check the module imports `Method`, `User`, `UserAccount`, `UnresolvedIdentity`
(lines 9-17); add what is missing.

**Verify**: ladder tests → this test fails with `AttributeError: ... LinkConflict`.

### Step 2: A discriminated result from `link()`, and `confirm()` that honours it

In `backend/identity/resolution.py`:

1. Add near the top (after `Resolution`):

   ```python
   class LinkConflict(Exception):
       """An admin's choice disagrees with an equal-or-stronger existing link.

       Raised rather than returning the existing link: a caller that asked to
       place an account on Bob and got Alice back has been told "yes" to a
       question it did not ask.
       """

       def __init__(self, account, kept_user_id: int, rejected_user_id: int):
           super().__init__(f"account {account.pk} is already linked to user {kept_user_id}")
           self.account = account
           self.kept_user_id = kept_user_id
           self.rejected_user_id = rejected_user_id
   ```

2. Give `link()` a way to say what happened without changing its return type
   for the automatic rungs (they *should* keep the stronger link silently — the
   ladder relies on it). Add a keyword `on_conflict: str = "keep"`; when
   `on_conflict == "raise"`, raise `LinkConflict` instead of returning
   `existing` in the disagreeing branch. Keep the evidence recording in both
   cases:

   ```python
       if existing is not None:
           keeps = existing.confirmed or existing.confidence >= confidence
           if existing.user_id != user.pk and keeps:
               _record_unresolved(account, evidence={"conflict": {...}})
               if on_conflict == "raise":
                   raise LinkConflict(account, existing.user_id, user.pk)
               return existing
   ```

3. `confirm()` passes `on_conflict="raise"` and only deletes the queue row
   after `link()` returned a row for the *target*:

   ```python
       link_row = link(unresolved.account, target, Method.MANUAL, confirmed=True,
                       evidence={...}, on_conflict="raise")
       # Only now: a conflict raised above and the row stays, so the
       # ambiguity remains visible in the console instead of vanishing.
       unresolved.delete()
       return link_row
   ```

   One subtlety: a *confirmed* existing link to the same target
   (`existing.user_id == user.pk and keeps`) returns `existing`, which is the
   right user — fine. A confirmed existing link to a *different* user is also a
   conflict (`keeps` is True) — the admin must `unlink` first; that is the
   `UnlinkView` path and is by design.

**Verify**: ladder tests → Step 1 passes; `test_confirming_a_proposal_is_the_only_thing_that_merges`
still passes.

### Step 3: Map the conflict to 409 in the view

In `backend/identity/views.py` `ConfirmView.post`, alongside the existing
`except ValueError`:

```python
        except api.LinkConflict as conflict:
            # The account already belongs to someone with an equal or stronger
            # claim. 409, with both ids: the admin can unlink and retry, or
            # accept the existing placement.
            return Response(
                {
                    "detail": "This account is already linked to another person.",
                    "kept_user_id": conflict.kept_user_id,
                    "rejected_user_id": conflict.rejected_user_id,
                },
                status=status.HTTP_409_CONFLICT,
            )
```

Export `LinkConflict` from `backend/identity/api.py` the same way `confirm` is
(read the file; it is a re-export module). Add a view test in the identity
views test file (find it; model on the existing confirm test there): POST
confirm with a `user_id` that conflicts → 409, and the `UnresolvedIdentity`
still exists.

**Verify**: `-k "identity or unresolved or confirm"` → all pass.

### Step 4: Row locks and an atomic counter

Still in `resolution.py`:

- Decorate `link` and `resolve` with `@transaction.atomic` (import is already
  there for `record_pair`; confirm at the top of the file).
- In both, fetch the account row under lock first so concurrent callers
  serialise per account:
  `Account.objects.select_for_update().filter(pk=account.pk).first()` (discard
  the result; the lock is the point). Add a comment: the webhook path and the
  sweep resolve the same accounts concurrently; two interleaved `link()` calls
  can each read "no existing link" and the weaker rung can win the write.
- In `_record_unresolved`, replace `row.attempts += 1 ... row.save()` with
  `UnresolvedIdentity.objects.filter(pk=row.pk).update(attempts=F("attempts") + 1)`
  and then `row.refresh_from_db(fields=["attempts"])` before returning;
  keep the evidence/proposal updates as a normal `save(update_fields=[...])`.
  Import `F` from `django.db.models`.

Add a race test (real transactions needed):

```python
@pytest.mark.django_db(transaction=True)
def test_concurrent_resolutions_of_one_account_do_not_downgrade_the_link(make_tenant):
    """Two workers resolve the same account at once; the stronger rung must win
    regardless of interleaving."""
    import threading
    from django.db import connection

    tenant = make_tenant()  # check make_tenant's signature in conftest
    user = User.objects.create(tenant=tenant, primary_email="victor@acme.example")
    account = resolution.ensure_account(tenant, kind=Account.Kind.EMAIL, value="victor@acme.example")

    errors = []

    def worker(method):
        try:
            resolution.link(account, user, method)
        except Exception as exc:  # noqa: BLE001 -- surfaced via the assertion below
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(m,)) for m in
               (Method.LOCAL_PART, Method.VCS_COMMIT_PAIR, Method.LOCAL_PART)]
    for t in threads: t.start()
    for t in threads: t.join()

    assert not errors
    assert UserAccount.objects.get(account=account).method == Method.VCS_COMMIT_PAIR
```

Note the module-level `pytestmark = pytest.mark.django_db` (line ~21) —
the per-test `transaction=True` marker overrides it. Check how `make_tenant`
is called elsewhere (`backend/tests/conftest.py`).

**Verify**: ladder tests → all pass including the race test (run it 3× to be
sure: `-p no:randomly --count` is not installed; just re-run the command).

### Step 5: Lint and full suite

**Verify**: `make lint` → `All checks passed!`; `make test` → all pass.

## Test plan

- Conflict on confirm (Step 1), 409 at the view (Step 3), concurrency (Step 4),
  plus existing ladder tests.
- Pattern: `backend/tests/test_identity_ladder.py`.

## Done criteria

- [ ] `make lint` exits 0; `make test` exits 0
- [ ] `grep -n "class LinkConflict" backend/identity/resolution.py` matches
- [ ] `grep -n "HTTP_409_CONFLICT" backend/identity/views.py` matches
- [ ] `grep -n "select_for_update" backend/identity/resolution.py` matches at least twice
- [ ] `grep -n 'F("attempts")' backend/identity/resolution.py` matches
- [ ] No files outside the in-scope list are modified
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back if:

- `link()`/`confirm()` no longer match the excerpts.
- `identity/api.py` is not a plain re-export module (exporting `LinkConflict`
  would need design).
- The race test deadlocks or fails intermittently after the lock is added —
  report the traceback; do not loosen the lock.
- Any existing ladder test starts failing because an automatic rung now raises
  (it must not — only `on_conflict="raise"` raises).

## Maintenance notes

- The SPA's identity console (not yet built — see `plans/README.md`, DIR-07)
  must render the 409 with both user ids and offer "unlink and retry".
- If a future rung is added with confidence 1.0, the tie semantics here apply
  to it automatically.
- Reviewer: confirm `_project_to_writer` is not called on the conflict path
  (it is after the early return/raise, so it is not).
- Deferred (BUG-06 remainder): `resolve_pending` iterates accounts outside the
  lock, which is fine — each `resolve` locks its own account.
