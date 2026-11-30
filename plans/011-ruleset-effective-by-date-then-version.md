# Plan 011: `AttributionRuleSet.effective()` picks the version in force at a moment, not the highest number

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/attribution/models.py backend/tests/test_attribution_periods.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P2
- **Effort**: S
- **Risk**: MED — changes which ruleset is selected for any tenant that has
  already back-dated a version
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

The ruleset model promises that "re-attributing a past period picks the version
effective then, not the newest one". `effective()` implements that with
`filter(effective_from__lte=at).order_by("-version").first()`. Version number and
effective date are independent — `derive(..., effective_from=...)` lets an admin
back-date a correction — so a v3 back-dated to January outranks a v2 effective in
February for *every* later moment, because v3 has the higher number and its
`effective_from` is `<= at`. A past month then re-attributes to a number that was
never reported, which is exactly what `link_pull_request`'s docstring and the
monthly close guarantee against.

## Current state

- `backend/attribution/models.py:118-131`:

  ```python
      @classmethod
      def effective(cls, tenant: Tenant, at: datetime | None = None) -> AttributionRuleSet:
          """The version in force at `at`, seeding the default ladder if none is."""
          at = at or timezone.now()
          found = (
              cls.objects.filter(tenant=tenant, effective_from__lte=at).order_by("-version").first()
          )
          if found is not None:
              return found
  ```

- `backend/attribution/models.py:87-93` — `effective_from = models.DateTimeField(default=timezone.now)`
  with the comment "Re-attributing a past period picks the version effective then, not the newest one."
- `backend/attribution/models.py:133-150` — `derive(rules, *, effective_from=None, ...)`
  → `build_ruleset(...)` (line 247) which assigns `version=(latest.version + 1)`.
- `Meta.indexes = [models.Index(fields=["tenant", "effective_from"])]` (line ~108) — the
  index the corrected ordering will use.
- Callers: `backend/vcs/matching.py:259`
  (`AttributionRuleSet.effective(pr.tenant, as_of or pr.opened_at)`) and
  `backend/attribution/periods.py:160` (close uses the end of the period).
- `backend/tests/test_attribution_periods.py:43-49` — the `versions` fixture:

  ```python
  @pytest.fixture
  def versions(tenant_a):
      """v1 seeded at tenant creation, v2 from March, v3 from April."""
      first = AttributionRuleSet.effective(tenant_a)
      second = first.derive(DEFAULT_RULES[:1], effective_from=MARCH, note="commit only")
      third = second.derive(DEFAULT_RULES[:2], effective_from=APRIL, note="commit and branch")
      return first, second, third
  ```

  and `test_effective_version_is_the_one_in_force_at_that_moment` (line 58)
  only exercises versions whose `effective_from` increases with the version
  number, so it cannot catch the defect. `MARCH`/`APRIL` are aware datetimes
  (`datetime(2026, 3, 1, tzinfo=UTC)`).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up && make migrate` | exit 0 |
| This test file | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_attribution_periods.py -q` | all pass |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` |

## Scope

**In scope**:
- `backend/attribution/models.py` — the `order_by` in `effective()` and its docstring
- `backend/tests/test_attribution_periods.py` — one new test

**Out of scope**:
- `build_ruleset` / version numbering — versions stay monotonic.
- `reapply_range`, `periods.py`, `matching.py` — callers do not change.
- Any data migration. Existing rows are not rewritten; see Maintenance notes.

## Git workflow

- Branch: `advisor/011-ruleset-effective-by-date-then-version`
- One commit: `fix(attribution): the effective ruleset is the latest by date, then by version`
- No AI attribution trailers. Do not push unless instructed.

## Steps

### Step 1: Failing test

Append to `backend/tests/test_attribution_periods.py`, after
`test_effective_version_is_the_one_in_force_at_that_moment`:

```python
def test_a_back_dated_version_does_not_outrank_a_later_effective_one(tenant_a):
    """Version numbers are creation order; effective_from is what is in force.

    v2 from February, then v3 back-dated to January: in March, v2 is in force.
    Ordering by version alone makes v3 win everywhere after January, which
    re-attributes February and March to rules that were never in force then.
    """
    january = datetime(2026, 1, 1, tzinfo=UTC)
    february = datetime(2026, 2, 1, tzinfo=UTC)
    first = AttributionRuleSet.effective(tenant_a)
    second = first.derive(DEFAULT_RULES[:1], effective_from=february, note="v2, from Feb")
    third = second.derive(DEFAULT_RULES[:2], effective_from=january, note="v3, back-dated to Jan")

    assert AttributionRuleSet.effective(tenant_a, january + timedelta(days=10)) == third
    assert AttributionRuleSet.effective(tenant_a, MARCH + timedelta(days=10)) == second
```

Check the file's imports: `datetime`, `UTC`, `timedelta`, `DEFAULT_RULES` are
already imported (lines 1-35) — confirm before running.

**Verify**: test-file command → the new test FAILS on the second assertion
(returns `third`).

### Step 2: Order by date, then version

In `backend/attribution/models.py`, change the query and extend the docstring:

```python
    @classmethod
    def effective(cls, tenant: Tenant, at: datetime | None = None) -> AttributionRuleSet:
        """The version in force at `at`, seeding the default ladder if none is.

        Latest `effective_from` wins; version number only breaks a tie between
        two versions effective from the same instant. A version's number is its
        creation order, and an admin may back-date a correction, so the two
        orders are independent -- ordering by version alone lets a back-dated
        v3 outrank a v2 that was genuinely in force later.
        """
        at = at or timezone.now()
        found = (
            cls.objects.filter(tenant=tenant, effective_from__lte=at)
            .order_by("-effective_from", "-version")
            .first()
        )
```

**Verify**: test-file command → all pass, including the existing
`test_effective_version_is_the_one_in_force_at_that_moment` and
`test_reattributing_a_past_pr_uses_the_version_effective_then`.

### Step 3: Lint and full suite

**Verify**: `make lint` → `All checks passed!`; `make test` → all pass.

## Test plan

- New: `test_a_back_dated_version_does_not_outrank_a_later_effective_one`.
- Existing effective-dating tests keep passing.
- Pattern: `backend/tests/test_attribution_periods.py` (Postgres only).

## Done criteria

- [ ] `make lint` exits 0
- [ ] `make test` exits 0; the new test exists and passes
- [ ] `grep -n 'order_by("-effective_from", "-version")' backend/attribution/models.py` matches
- [ ] No files outside the in-scope list are modified
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back if:

- `effective()` no longer matches the excerpt (already changed).
- Any *existing* test in `test_attribution_periods.py` or
  `backend/tests/test_attribution_rules.py` fails after Step 2 — report which;
  do not weaken it.
- You find a caller that relies on "highest version" semantics deliberately
  (grep `order_by("-version")` in `backend/attribution/`, `backend/vcs/`); `build_ruleset`'s
  `latest` lookup is expected and fine.

## Maintenance notes

- Operators with production data: before deploying, run (read-only) a check for
  tenants where a higher version has an earlier `effective_from` than a lower
  one — those tenants' *open* periods will re-attribute differently after this
  change. Closed periods are unaffected (`ClosedPeriod` snapshots are immutable).
  Suggested query in `manage.py shell`:
  `AttributionRuleSet.objects.order_by("tenant_id", "version").values_list("tenant_id", "version", "effective_from")`
  and look for non-monotonic `effective_from` within a tenant.
- Reviewer: confirm the `(tenant, effective_from)` index still serves the query.
- Deferred: the admin API does not yet expose `derive` with `effective_from`
  (see `plans/README.md`, DIR-09); when it does, consider refusing an
  `effective_from` inside a closed period at the API boundary.
