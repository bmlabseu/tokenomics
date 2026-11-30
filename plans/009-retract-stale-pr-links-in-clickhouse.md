# Plan 009: A retracted session→PR link is retracted in ClickHouse too

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/vcs/matching.py backend/vcs/tasks.py backend/vcs/models.py backend/vcs/migrations clickhouse/migrations backend/tests/test_analytics_mirrors.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED — a new ClickHouse migration that redefines `v_request_attributed`; every rollup reads that view
- **Depends on**: `plans/008-test-branch-switch-mid-session.md` (must be DONE first)
- **Category**: bug
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`link_pull_request` is idempotent in Postgres: it deletes every
`SessionPRLink` for the PR and recreates the current matches. The ClickHouse
mirror is insert-only. A link that is *narrowed* is replaced (the
`ReplacingMergeTree` key is `(tenant_id, session_id, pr_number)`), but a link
that is *removed* — a branch rename, a force-push that rewrites the head SHAs,
a rule-set change that drops a rung — has nothing to replace it, so it stays
live in `tokenomics.session_pr_link` forever. `v_request_attributed` picks
`argMax(pr_number, link_confidence)`, so a stale `commit_sha` link (1.0)
outranks the correct current `branch` link (0.9) indefinitely, and every rollup
rebuild recomputes from it. The retracted attribution keeps billing the PR.

After this plan: a removed link produces a tombstone row that the view filters
out, so ClickHouse converges to Postgres on the next mirror run.

## Current state

- `backend/vcs/matching.py:334-357` — delete + recreate:

  ```python
      SessionPRLink.objects.filter(pull_request=pr).delete()
      SessionPRLink.objects.bulk_create(
          [
              SessionPRLink(
                  tenant=pr.tenant,
                  session=match.subject,
                  pull_request=pr,
                  method=match.rule.method,
                  confidence=match.rule.confidence,
                  window_start=match.window_start,
                  window_end=match.window_end,
              )
              for match in matches
          ]
      )
  ```

- `backend/vcs/tasks.py:203-239` — `mirror_pr_links(minutes=None, ch=None, database="tokenomics")`
  selects `SessionPRLink.objects.filter(created_at__gte=since)` and inserts rows
  with `COLUMNS = [tenant_id, session_id, pr_number, repo_key, method, confidence, window_start, window_end, updated_at]`
  (`tasks.py:34-44`), `MIRROR_LOOKBACK = timedelta(hours=1)` (line 26),
  `BATCH = 5_000`. A comment at line 24 already notes: "link_pull_request
  deletes and recreates a PR's links, so created_at is the …" — read the whole
  comment; it is the reasoning this plan extends.
- `backend/vcs/models.py:108-148` — `SessionPRLink(tenant, session, pull_request, method, confidence, window_start, window_end, created_at)`,
  `unique_together = [("session", "pull_request", "window_start")]`.
- `clickhouse/migrations/0004_session_pr_link.sql` — the table:

  ```sql
  CREATE TABLE IF NOT EXISTS tokenomics.session_pr_link
  (
      tenant_id           LowCardinality(String),
      session_id          String,
      pr_number           UInt32,
      repo_key            String,
      method              LowCardinality(String),
      confidence          Float32,
      window_start        DateTime64(3),
      window_end          DateTime64(3),
      updated_at          DateTime DEFAULT now()
  )
  ENGINE = ReplacingMergeTree(updated_at)
  ORDER BY (tenant_id, session_id, pr_number);
  ```

- `clickhouse/migrations/0016_pr_developer_rollup.sql` — the *current*
  definition of `v_request_attributed` (one long line). The link side is:

  ```sql
  LEFT JOIN (SELECT tenant_id, session_id, pr_number, repo_key, method, confidence,
             window_start, window_end FROM tokenomics.session_pr_link FINAL) AS pl
    ON (f.tenant_id = pl.tenant_id) AND (f.session_id = pl.session_id)
  ```

  Grep `clickhouse/migrations/*.sql` for `CREATE VIEW tokenomics.v_request_attributed`
  and confirm 0016 is the latest definition (later migrations 0017–0022 must not
  redefine it; if one does, that is the definition to copy).
- Latest ClickHouse migration is `0022_session_step_aggregates.sql` → new file
  is `0023_...`. Runner: `backend/analytics/ch_migrations.py` applies files in
  name order, statement by statement, no transaction.
- Existing scoped-mutation shapes to copy (bound parameters, never interpolated
  tenant ids): `backend/analytics/tasks.py:257-270` (`rebuild`: `DELETE FROM {db}.{table} WHERE tenant_id = {tenant_id:String} AND day BETWEEN ...`)
  and `backend/tenants/retention.py:120-135` (`ALTER TABLE ... DELETE WHERE tenant_id = {tenant_id:String} ...`).
  This plan deliberately does **not** use mutations for retraction (they are
  async and expensive per PR); it uses tombstone rows.
- Tests: `backend/tests/test_analytics_mirrors.py` — fixtures `now`, `session`
  (creates a Tenant + Session), `ch` harness; `test_commit_match_survives_the_mirror_and_reaches_the_view`
  (line 144) is the pattern: `link_pull_request(pr)`, `mirror_pr_links(ch=ch.client, database=ch.database)`,
  `ch.insert("event_raw", [ch.event(tenant_id, session_id, ts, cost=4200)], EVENT_COLUMNS)`,
  `ch.attributed(tenant_id)`.
- Plan 008 added `test_a_branch_switch_splits_the_sessions_cost_between_two_prs`
  to the same file; it must stay green.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up && make migrate && make ch-migrate` | exit 0 |
| Make Django migration | `cd backend && ../.venv/bin/python manage.py makemigrations vcs -n sessionprlink_retraction` | `backend/vcs/migrations/000N_sessionprlink_retraction.py` |
| Migration check | `cd backend && ../.venv/bin/python manage.py makemigrations --check --dry-run` | `No changes detected` |
| ClickHouse migrate | `make ch-migrate` | applies 0023 |
| Mirror tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_analytics_mirrors.py backend/tests/test_attribution_clickhouse.py backend/tests/test_analytics_clickhouse.py -q` | all pass, none skipped |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` |

## Scope

**In scope**:
- `clickhouse/migrations/0023_session_pr_link_tombstones.sql` (new)
- `backend/vcs/models.py` — new `SessionPRLinkRetraction` model
- `backend/vcs/migrations/000N_sessionprlink_retraction.py` (generated)
- `backend/vcs/matching.py` — `link_pull_request` records retractions
- `backend/vcs/tasks.py` — `mirror_pr_links` emits tombstones
- `backend/tests/test_analytics_mirrors.py` — new tests

**Out of scope**:
- Any other ClickHouse view or rollup — they read `v_request_attributed` and
  inherit the fix.
- `ingest/tasks.py` (interval mirror), `analytics/tasks.py` (rollups).
- Replacing tombstones with `ALTER TABLE ... DELETE` — rejected (see Why).

## Git workflow

- Branch: `advisor/009-retract-stale-pr-links-in-clickhouse`
- Commits per step: `feat(clickhouse): tombstone column on session_pr_link`,
  `fix(vcs): record and mirror retracted session-PR links`,
  `test(vcs): a retracted link stops billing the PR`
- No AI attribution trailers. Do not push unless instructed.

## Steps

### Step 1: Failing ClickHouse test — a retracted link keeps billing today

Append to `backend/tests/test_analytics_mirrors.py`:

```python
def test_a_retracted_link_stops_billing_the_pr(ch, session, now):
    """link_pull_request drops a link in Postgres when the evidence goes away.
    The mirror must drop it in ClickHouse too, or argMax keeps picking the
    stale, higher-confidence link forever."""
    repository = Repository.objects.create(tenant=session.tenant, repo_key=REPO)
    pr = PullRequest.objects.create(
        external_id="PR_fixture", tenant=session.tenant, repository=repository,
        number=42, head_branch="feature/a", base_branch="main",
        state=PullRequest.State.OPEN, opened_at=now - timedelta(days=1),
        commit_shas=["abc123"],
    )
    commit = SessionCommit.objects.create(
        tenant=session.tenant, session=session, repo_key=REPO, sha="abc123",
        observed_at=now - timedelta(hours=1),
    )
    assert link_pull_request(pr) == 1
    assert mirror_pr_links(ch=ch.client, database=ch.database) == 1

    tenant_id = str(session.tenant.pk)
    ch.insert(
        "event_raw",
        [ch.event(tenant_id, session.session_id, now - timedelta(minutes=30), cost=4200)],
        EVENT_COLUMNS,
    )
    assert [row["pr_number"] for row in ch.attributed(tenant_id)] == [42]

    # The evidence goes away: a force-push rewrote the PR's commits.
    commit.delete()
    pr.commit_shas = ["ffffff"]
    pr.save(update_fields=["commit_shas"])
    assert link_pull_request(pr) == 0
    assert not SessionPRLink.objects.filter(pull_request=pr).exists()

    mirror_pr_links(ch=ch.client, database=ch.database)

    rows = ch.attributed(tenant_id)
    assert [(row["pr_number"], row["attribution"]) for row in rows] == [(0, "repo_only")]
```

Confirm `SessionCommit` is imported in the module (it is, line ~14) and what
`attribution` value a request with a session interval but no link gets — the
`session` fixture may or may not create an interval; if there is none, the
expected value is `"unattributed"` and `repo_key` is `''`. Read the fixture and
set the expectation accordingly.

**Verify**: mirror tests → this test FAILS at the final assertion (still `42`).

### Step 2: ClickHouse migration 0023 — tombstone column + view filter

Create `clickhouse/migrations/0023_session_pr_link_tombstones.sql`:

```sql
-- A retracted link must be retracted here too.
--
-- session_pr_link is a ReplacingMergeTree keyed on (tenant, session, PR), so a
-- narrowed window replaces the old row -- but a link that Postgres deleted has
-- nothing to replace it, and the view's argMax keeps choosing it. A tombstone
-- is a normal row with deleted = 1 and a newer updated_at: it wins the replace,
-- and the view drops it. Rows, not mutations: ALTER TABLE ... DELETE is
-- asynchronous and rewrites parts, and link_pull_request runs on every webhook.

ALTER TABLE tokenomics.session_pr_link
    ADD COLUMN IF NOT EXISTS deleted UInt8 DEFAULT 0;

DROP VIEW IF EXISTS tokenomics.v_request_attributed;

CREATE VIEW tokenomics.v_request_attributed AS
<the exact body from 0016, with the link subquery changed to:>
    LEFT JOIN (SELECT tenant_id, session_id, pr_number, repo_key, method, confidence,
               window_start, window_end FROM tokenomics.session_pr_link FINAL WHERE deleted = 0) AS pl
```

Copy the view body from the latest definition verbatim (see Current state —
grep to confirm it is 0016) and change only the link subquery. Do not
reformat the rest; a diff of the two definitions should show one line.

Also, in the same file, make the table's own `FINAL` filtering correct for the
harness tests that read `session_pr_link` directly: none do today (grep
`backend/tests` for `session_pr_link FINAL`); if one does, it must add `WHERE deleted = 0`.

**Verify**: `make ch-migrate` → applies 0023 with no error; the ClickHouse
harness (`test_analytics_clickhouse.py`) still passes — it applies every
migration from scratch, so this also proves the file is idempotent-safe on a
fresh database.

### Step 3: Postgres — record what was retracted

In `backend/vcs/models.py`, add after `SessionPRLink`:

```python
class SessionPRLinkRetraction(models.Model):
    """A (session, PR) link that link_pull_request removed.

    The ClickHouse mirror is insert-only, so a deleted link needs a row to
    say so. Append-only: the mirror reads rows newer than its lookback and
    writes a tombstone for each; nothing updates them.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    session = models.ForeignKey(Session, on_delete=models.CASCADE)
    pull_request = models.ForeignKey(PullRequest, on_delete=models.CASCADE)
    retracted_at = models.DateTimeField(auto_now_add=True, db_index=True)
```

Generate the migration. In `backend/vcs/matching.py` `link_pull_request`,
replace the delete with a diff:

```python
    existing = {
        link.session_id: link for link in SessionPRLink.objects.filter(pull_request=pr)
    }
    kept = {match.subject.pk for match in matches}
    SessionPRLinkRetraction.objects.bulk_create(
        [
            SessionPRLinkRetraction(tenant=pr.tenant, session_id=session_id, pull_request=pr)
            for session_id in existing
            if session_id not in kept
        ]
    )
    SessionPRLink.objects.filter(pull_request=pr).delete()
    SessionPRLink.objects.bulk_create([...unchanged...])
```

Add a comment above the retraction: why a deleted link needs a row (the mirror
is insert-only). Import the model at the top with the other `vcs.models`
imports.

**Verify**: `makemigrations --check --dry-run` → `No changes detected`;
`make test`'s Postgres-only ladder tests (`backend/tests/test_audit_attribution_ladder.py`,
`test_attribution_rules.py`) still pass.

### Step 4: Mirror emits tombstones

In `backend/vcs/tasks.py` `mirror_pr_links`, after building `rows` from links,
add tombstone rows for retractions in the same lookback and insert them in the
same call (they share `COLUMNS` plus `deleted`):

```python
    retractions = (
        SessionPRLinkRetraction.objects.filter(retracted_at__gte=since)
        .select_related("session", "pull_request", "pull_request__repository")
        .order_by("pk")
        .iterator(chunk_size=BATCH)
    )
    tombstones = [
        [
            str(r.tenant_id), r.session.session_id, r.pull_request.number,
            r.pull_request.repository.repo_key, "", 0.0,
            r.retracted_at, r.retracted_at, now, 1,
        ]
        for r in retractions
    ]
    rows = [[*row, 0] for row in rows] + tombstones
```

and insert with `column_names=[*COLUMNS, "deleted"]`. Keep the `if not rows: return 0`
guard after the concatenation. Update the return value to count both. Update
the comment at `tasks.py:24` to mention retractions.

Note the ordering hazard: a link deleted and recreated in the same
`link_pull_request` call (same session still matched) is *not* retracted (the
diff in Step 3 excludes kept sessions), so no tombstone ever races a live row
for the same key. A session retracted and later re-linked gets a newer live
row with `deleted = 0` and a newer `updated_at`, which wins the replace.

**Verify**: mirror tests → Step 1's test passes; plan 008's
`test_a_branch_switch_splits_the_sessions_cost_between_two_prs` and
`test_commit_match_survives_the_mirror_and_reaches_the_view` still pass.

### Step 5: Re-link after retraction

Append one more test: after the retraction in Step 1's scenario, restore the
commit evidence, `link_pull_request(pr)` → 1, mirror, and assert the request is
attributed to 42 again (`commit_exact`). This proves a tombstone does not
poison the key.

**Verify**: passes.

### Step 6: Lint, migrations, full suite

**Verify**: `make lint` → `All checks passed!`; `makemigrations --check` clean;
`make test` → all pass; the three ClickHouse test files run un-skipped.

## Test plan

- `test_a_retracted_link_stops_billing_the_pr` (Step 1) and the re-link test
  (Step 5) in `backend/tests/test_analytics_mirrors.py`.
- Plan 008's tests and the existing mirror/attribution ClickHouse tests keep
  passing.
- `backend/tests/test_analytics_clickhouse.py` proves 0023 applies on a fresh DB.

## Done criteria

- [ ] `make lint` exits 0; `make test` exits 0
- [ ] `clickhouse/migrations/0023_session_pr_link_tombstones.sql` exists and `grep -c "WHERE deleted = 0" clickhouse/migrations/0023_session_pr_link_tombstones.sql` ≥ 1
- [ ] `grep -n "class SessionPRLinkRetraction" backend/vcs/models.py` matches; Django migration exists; `makemigrations --check` clean
- [ ] `grep -n "SessionPRLinkRetraction" backend/vcs/matching.py backend/vcs/tasks.py` matches in both
- [ ] ClickHouse tests ran against a real server (no skips)
- [ ] No files outside the in-scope list are modified
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back if:

- Plan 008 is not marked DONE in `plans/README.md`.
- A migration after 0016 already redefines `v_request_attributed` and its body
  differs from 0016 — copy from the latest, and report which.
- `ALTER TABLE ... ADD COLUMN` on `session_pr_link` fails (e.g. the table is
  replicated in the target environment) — report; do not switch to a mutation.
- Step 1's test does not fail before the fix (the bug is already fixed or the
  fixture does not exercise the path).
- Any rollup test in `backend/tests/test_*clickhouse.py` changes result after 0023.

## Maintenance notes

- `SessionPRLinkRetraction` is append-only and grows with re-attribution
  churn; add it to Postgres retention when that exists.
- Tombstones stay in `session_pr_link` until the `ReplacingMergeTree` merges;
  every reader must go through `v_request_attributed` or filter `deleted = 0`
  itself. Reviewer: grep for direct readers of `session_pr_link`.
- If `mirror_pr_links` ever moves to a watermark instead of a lookback, the
  retraction query must use the same watermark.
- Deferred: a periodic "reconcile Postgres links vs ClickHouse" job that emits
  tombstones for anything ClickHouse has that Postgres does not — belt and
  braces for a mirror run that was missed; out of scope here.
