# Plan 006: `team_summary` always accounts for the unassigned pool, and honours `keep` on it

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/analytics/queries.py backend/attribution/sharing.py backend/attribution/buckets.py backend/tests/test_audit_team_sharing_wiring.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`CLAUDE.md` invariant 11 says shared and unattributed cost are *rows*, so that
"sum of parts == invoice" is a testable property, and invariant 12 says share
coefficients are computed over the unfiltered set with the filtered-out portion
binned and dropped. `team_summary` is the one production caller of the sharing
engine, and it breaks both:

1. When every named team has zero direct spend (a quiet week, a fresh tenant, a
   narrow window) the sharing engine reports the whole pool as
   `unallocable_micros`. `_team_rows_with_sharing` never reads that field, so the
   pool is neither spread, nor binned, nor shown. The team list sums to strictly
   less than the invoice with no error anywhere.
2. The `__unassigned__` pool row is popped *before* `allocate(..., keep=keep)` is
   called and appended unconditionally afterwards, so a caller that filters to a
   subset of teams (`keep=["platform"]`) still receives the organisation-wide
   unassigned bucket. That leaks a figure outside the caller's scope and inflates
   any client-side total.

After this plan: the response always conserves the pool (spread, or shown as a
reserved row), and `keep` applies to every row including the pool.

## Current state

- `backend/analytics/queries.py` — `team_summary` (line 502) runs `TEAM_SUMMARY`
  SQL and hands the rows to `_team_rows_with_sharing` (line 569) when `share` or
  `keep` is given. `_team_row` (line 546) builds the response row.
- `backend/attribution/sharing.py` — `allocate()` (line ~100) distributes pools;
  `Result.unallocable_micros` (line ~52) receives any pool amount whose weights
  sum to zero (line ~129-131).
- `backend/attribution/buckets.py` — the reserved row vocabulary (`UNASSIGNED`,
  `SHARED`, `UNALLOCATED`, ...). `UNASSIGNED` is imported by `queries.py:19`.
- `backend/tests/test_audit_team_sharing_wiring.py` — stubs `TenantQuery` with
  four rows (three teams + one `team_id: ""` unassigned row) and asserts
  conservation and filter behaviour. **Pattern to copy for the new tests.**

The defect, verbatim (`backend/analytics/queries.py:569-594`):

```python
def _team_rows_with_sharing(
    rows: list[dict], share: str | None, keep: list[str] | None
) -> list[dict]:
    from attribution.buckets import SHARED
    from attribution.sharing import Direct, allocate

    by_team = {(row["team_id"] or UNASSIGNED): row for row in rows}
    pool = by_team.pop(UNASSIGNED, None)
    pool_micros = pool["cost_usd_micros"] if pool and share else 0

    # Coefficients come from the whole population, never the filtered subset --
    # otherwise a team's shared cost changes depending on what else is on screen.
    result = allocate(
        [Direct(team, {"total": row["cost_usd_micros"]}) for team, row in by_team.items()],
        pools={SHARED: {"total": pool_micros}} if pool_micros else None,
        keep=keep,
    )

    out = [
        _team_row(by_team[a.key], a.shared_micros, share if a.shared_micros else None)
        for a in result.allocations
    ]
    # An unspread pool stays visible as its own row rather than disappearing.
    if pool and not pool_micros:
        out.append(_team_row(pool))
    return out
```

`result.unallocable_micros` is never read. `keep` is passed into `allocate`
only, so the `pool` row appended at the end is never filtered.

The engine side that produces the lost amount (`backend/attribution/sharing.py`,
inside `allocate`):

```python
        for token_type, amount in by_token_type.items():
            if amount == 0:
                continue
            weights = _weights(rows, token_type)
            if sum(weights.values()) <= 0:
                unallocable += amount
                continue
```

and `_weights` falls back to each subject's total direct spend, so the
zero-weight case is exactly "no team has any direct spend".

`_team_row` (`queries.py:546-567`) accepts `(row, shared_micros=0, method=None)`
and reads `row["team_id"]`, `row["developers"]`, `row["sessions"]`,
`row["requests"]`, `row["cost_usd_micros"]`, `row["input_tokens"]`,
`row["output_tokens"]`, `row.get("cost_subscription_micros", 0)`.

How the SPA renders reserved keys (`web/src/views/TeamsView.vue:106-115`): rows
whose `team_id` satisfies `isReserved()` get a bucket label and tooltip — so an
`__unassigned__` row with the pool amount renders correctly today and needs no
frontend change.

Conventions: comments explain *why*; test names are sentences; money is
integer micros; the sharing module's own docstring
(`sharing.py:1-13`) is the authority on the two invariants.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up` | postgres/redis/clickhouse healthy |
| Migrate | `make migrate && make ch-migrate` | exit 0 |
| This test file | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_audit_team_sharing_wiring.py -q` | all pass |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` |

## Scope

**In scope** (the only files you should modify):
- `backend/analytics/queries.py` — `_team_rows_with_sharing` only
- `backend/tests/test_audit_team_sharing_wiring.py` — add tests

**Out of scope** (do NOT touch, even though they look related):
- `backend/attribution/sharing.py` — the engine is correct; the caller drops its
  output. Changing the engine changes every future caller.
- `TEAM_SUMMARY` / `TEAM_SUMMARY_FOR_TEAM` SQL — no schema or query change is
  needed.
- `web/src/views/TeamsView.vue` — reserved rows already render.
- The per-token-type sharing shape (`Direct(team, {"total": ...})` collapses
  token types to one scalar). That is a separate, larger change (see
  `plans/README.md` "considered and rejected"). Do not widen it here.

## Git workflow

- Branch: `advisor/006-team-summary-conserves-the-shared-pool`
- One commit; subject style from `git log`: `fix(analytics): team_summary keeps the unassigned pool visible and filterable`
- No `Co-Authored-By`, no `Claude-Session`, no "Generated with" lines — `CLAUDE.md` forbids agent attribution.
- Do NOT push or open a PR unless the operator instructed it.

## Steps

### Step 1: Write the failing tests first

In `backend/tests/test_audit_team_sharing_wiring.py`, next to
`test_conservation`, add two tests. Reuse the module's `stub`, `window`,
`scope` fixtures and `_by_team` helper (read the file — the `stub` fixture
monkeypatches `TenantQuery.run` to return `ROWS`; you will need a variant that
returns rows where every named team has `cost_usd_micros: 0`).

```python
ZERO_DIRECT_ROWS = [
    {**row, "cost_usd_micros": 0} if row["team_id"] else row for row in ROWS
]


def test_a_pool_nobody_can_absorb_is_still_a_row(monkeypatch, window, scope):
    """Invariant 11: the pool is a row, never a silent shortfall.

    With no direct spend anywhere the engine cannot compute a coefficient and
    reports the whole pool as unallocable. That amount must still be on the
    page, or the team list sums to less than the invoice.
    """
    monkeypatch.setattr(queries.TenantQuery, "run", lambda self, sql, params: ZERO_DIRECT_ROWS)

    rows = queries.team_summary(window, scope, share="proportional")

    total = sum(row["cost"]["value"] for row in rows)
    assert total == sum(r["cost_usd_micros"] for r in ZERO_DIRECT_ROWS)
    assert UNASSIGNED in {row["team_id"] for row in rows}


def test_keep_applies_to_the_unassigned_row_too(stub, window, scope):
    """A filtered view must not carry the org-wide pool past the filter."""
    rows = queries.team_summary(window, scope, keep=["platform"])

    assert {row["team_id"] for row in rows} == {"platform"}

    rows = queries.team_summary(window, scope, keep=["platform", UNASSIGNED])

    assert {row["team_id"] for row in rows} == {"platform", UNASSIGNED}
```

Check how `stub` is implemented before writing the monkeypatch line — match its
exact target (it may patch `queries.TenantQuery.run` or a module-level helper).

**Verify**: run the test file → the two new tests FAIL (first: total is short by
200_000 / `__unassigned__` missing; second: `__unassigned__` present when it
should not be). All pre-existing tests still pass.

### Step 2: Conserve the pool and filter it

Replace the tail of `_team_rows_with_sharing` so that (a) whatever the engine
could not allocate comes back as the pool row, and (b) the pool row goes through
the same `keep` filter as everything else:

```python
    out = [
        _team_row(by_team[a.key], a.shared_micros, share if a.shared_micros else None)
        for a in result.allocations
    ]

    # Invariant 11: the pool is a row, never a null. Two ways it stays a row:
    # sharing was not requested, or it was and the engine found no basis to
    # spread it (nobody had direct spend). `unallocable_micros` is the engine's
    # word for the second case and dropping it is a silent shortfall against
    # the invoice.
    unspread = pool["cost_usd_micros"] if pool and not pool_micros else result.unallocable_micros
    if pool and unspread:
        kept = keep is None or UNASSIGNED in keep
        if kept:
            out.append(_team_row({**pool, "cost_usd_micros": unspread}))
    return out
```

Notes for the executor:
- When `share` is set and the pool was fully spread, `unallocable_micros` is 0
  and no pool row is appended — same as today.
- When `share` is set and *partially* spread (cannot happen with a single
  `"total"` token type, but keep the code honest), the remainder is the row.
- `keep` semantics match `allocate`: `None` keeps everything; a list keeps only
  named keys, so the pool row is kept only when `UNASSIGNED` is in the list.

**Verify**: run the test file → all tests pass, including the two new ones and
the existing `test_conservation` / `test_a_filter_does_not_inflate_the_kept_team`.

### Step 3: Lint and full suite

**Verify**: `make lint` → `All checks passed!`; `make test` → all pass.

## Test plan

- `test_a_pool_nobody_can_absorb_is_still_a_row` — zero-direct teams, `share`
  set: totals conserve and the reserved row is present.
- `test_keep_applies_to_the_unassigned_row_too` — `keep` without and with
  `UNASSIGNED`.
- Existing `test_conservation` and `test_a_filter_does_not_inflate_the_kept_team`
  keep passing (they pin the spread path).
- Pattern: `backend/tests/test_audit_team_sharing_wiring.py` (stubbed
  `TenantQuery`, no ClickHouse).
- Verification: the test-file command above → all pass, 2 new.

## Done criteria

- [ ] `make lint` exits 0
- [ ] `make test` exits 0; the two new tests exist and pass
- [ ] `grep -n "unallocable_micros" backend/analytics/queries.py` returns at least one match
- [ ] No files outside the in-scope list are modified (`git status`)
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back (do not improvise) if:

- `_team_rows_with_sharing` in `backend/analytics/queries.py` no longer matches
  the excerpt above (someone already changed the pool handling).
- The `stub` fixture cannot be adapted to return alternative rows without
  touching other test files.
- `allocate()`'s `Result` no longer has `unallocable_micros`.
- The fix appears to require changing `attribution/sharing.py` or the SQL.

## Maintenance notes

- If sharing ever becomes per-token-type at this call site (the engine already
  supports it), `unspread` must be computed per pool bucket; the conservation
  test will catch a miss.
- Reviewers: check that a filtered call with `share="proportional"` still
  returns the *unfiltered* coefficients (invariant 12) — this plan does not
  touch that path, and `test_a_filter_does_not_inflate_the_kept_team` guards it.
- Deferred: `Result.coefficients` is also unread; surfacing "what share each
  team absorbed" on the page is a product decision, not a bug.
