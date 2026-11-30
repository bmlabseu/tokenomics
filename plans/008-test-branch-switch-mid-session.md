# Plan 008: Pin the branch-switch-mid-session claim with tests before touching link retraction

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/vcs/matching.py backend/ingest/models.py backend/tests/test_audit_attribution_ladder.py backend/tests/test_analytics_mirrors.py backend/tests/test_analytics_clickhouse.py clickhouse/migrations/0004_session_pr_link.sql clickhouse/migrations/0016_pr_developer_rollup.sql`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: LOW (test-only)
- **Depends on**: none — and `plans/009-*` depends on THIS plan
- **Category**: tests
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`CLAUDE.md` invariant 7 and the README both rest the product on one claim: a
session that spends twenty minutes on `feature/x` and two hours on `main`
contributes twenty minutes of spend to the `feature/x` PR, not two hours and
twenty. `observe_intervals` says so in its docstring. No test exercises it:
every test in the ladder suite creates exactly one `SessionInterval` per
session, and no test links one session to two pull requests. A regression that
billed both PRs the whole session would pass CI.

Plan 009 changes how retracted links reach ClickHouse. It must not be attempted
without this characterisation net in place first.

## Current state

- `backend/vcs/matching.py:163-200` — `observe_intervals` clamps each interval to
  the PR's rule window:

  ```python
  @OBSERVERS.register(AttributionRule.Observation.INTERVAL)
  def observe_intervals(context: Context, rule: AttributionRule):
      """Observe the session timeline, not the session as a whole.

      A session that spends twenty minutes on `feature/x` and two hours on `main`
      must contribute twenty minutes of spend to the PR, not two hours and twenty
      minutes.
      """
      pr = context.pr
      start, end = _window_for(pr, rule)

      intervals = (
          SessionInterval.objects.filter(
              tenant=pr.tenant,
              repo_key=pr.repository.repo_key,
              branch__in=branch_aliases(pr.head_branch),
              valid_from__lte=end,
          )
          .exclude(valid_to__lt=start)
          .select_related("session")
      )

      for interval in intervals:
          # Clamp to the intersection so an interval left open by a crashed
          # session cannot bill a PR for unbounded time.
          window_start = max(interval.valid_from, start)
          window_end = min(interval.valid_to or timezone.now(), end)
  ```

- `backend/vcs/matching.py:86-89` — `_rule_window`:
  `start = pr.opened_at - lookback; end = (pr.merged_at or pr.closed_at or timezone.now()) + grace`.
- `backend/vcs/matching.py:295-357` — `link_pull_request(pr, changed_paths=None, *, ruleset=None, as_of=None) -> int`
  deletes every `SessionPRLink` for the PR and bulk-creates the matches.
- `backend/ingest/models.py:46-79` — `SessionInterval(tenant, session, seq, repo_key, branch, head_sha, valid_from, valid_to, created_at)`, `unique_together = [("session", "seq")]`.
- `backend/vcs/models.py:108-148` — `SessionPRLink(tenant, session, pull_request, method, confidence, window_start, window_end, created_at)`.
- `backend/tests/test_audit_attribution_ladder.py` — fixtures `now`, `repository`
  (via `tenant_a` from `backend/tests/conftest.py`) and helpers:

  ```python
  def make_pr(tenant, repository, opened_at, **kwargs):
      return PullRequest.objects.create(
          external_id="PR_fixture",
          tenant=tenant,
          repository=repository,
          number=kwargs.pop("number", 42),
          head_branch=kwargs.pop("head_branch", "feature/a"),
          base_branch="main",
          state=kwargs.pop("state", PullRequest.State.OPEN),
          opened_at=opened_at,
          commit_shas=kwargs.pop("commit_shas", ["abc123"]),
          **kwargs,
      )

  def make_session(tenant, started_at, last_seen_at, session_id="sess-1"): ...

  def make_interval(session, valid_from, valid_to, branch="feature/a", repo_key=REPO, seq=0): ...
  ```

  Note `make_pr` defaults `commit_shas=["abc123"]` — pass `commit_shas=[]` so the
  commit rung cannot fire and the branch rung is what is under test. Every PR in
  one tenant needs a distinct `external_id`? Check the `PullRequest` constraints
  in `backend/vcs/models.py:45-90` (there is a uniqueness on
  `(repository, number)`; `external_id` may also be constrained — read it).

- ClickHouse side, `backend/tests/test_analytics_mirrors.py` shows the full
  Postgres → mirror → `v_request_attributed` path. Its `session` fixture creates
  a tenant + `Session`; `test_commit_match_survives_the_mirror_and_reaches_the_view`
  (line 144) does `link_pull_request(pr)`, `mirror_pr_links(ch=ch.client, database=ch.database)`,
  inserts an `event_raw` row with `ch.event(tenant_id, session_id, ts, cost=4200)`
  and reads `ch.attributed(tenant_id)` (rows of `v_request_attributed`, ordered
  by `ts`, with `pr_number`, `attribution`, `cost_usd_derived_micros`).
  Intervals reach ClickHouse through `ingest.tasks.mirror_session_intervals`
  (see `test_mirrored_intervals_drive_the_asof_join`, line 49, for the call
  shape) or directly via `ch.insert("session_interval", rows, harness.INTERVAL_COLUMNS)`.
- The view (`clickhouse/migrations/0016_pr_developer_rollup.sql`) places each
  request on the most recent interval via `ASOF LEFT JOIN session_interval FINAL`
  and then picks `argMax(pr_number, link_confidence)` among links whose
  `[window_start, window_end]` contains the request `ts`.

Harness (`backend/tests/test_analytics_clickhouse.py`): rebind
`ch_conn = harness.ch_conn; ch_server = harness.ch_server; ch = harness.ch`,
`pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]`;
`INTERVAL_COLUMNS = [tenant_id, session_id, seq, repo_key, branch, valid_from, valid_to]`
(read lines 37-45 to confirm order); `T0 = datetime(2026, 3, 1, 10, 0)`.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up && make migrate && make ch-migrate` | exit 0 |
| Ladder tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_audit_attribution_ladder.py -q` | all pass |
| Mirror tests | same env, `.venv/bin/pytest backend/tests/test_analytics_mirrors.py -q` | all pass (not skipped — if "need a real ClickHouse" appears, ClickHouse env is wrong) |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` |

## Scope

**In scope** (the only files you should modify):
- `backend/tests/test_audit_attribution_ladder.py` (append tests)
- `backend/tests/test_analytics_mirrors.py` (append one test)

**Out of scope**:
- Any file under `backend/vcs/`, `backend/ingest/`, `backend/attribution/`,
  `clickhouse/` — this plan is characterisation only. If a new test fails
  against current code, that is a finding to report, not a thing to fix here.

## Git workflow

- Branch: `advisor/008-test-branch-switch-mid-session`
- One commit: `test(attribution): pin that a session's spend follows its branch timeline`
- No AI attribution trailers. Do not push unless instructed.

## Steps

### Step 1: Postgres-level test — one session, two branches, two PRs

Append to `backend/tests/test_audit_attribution_ladder.py`:

```python
# ---------------------------------------------------------------------------
# Branch switch mid-session -- the claim the product rests on
# ---------------------------------------------------------------------------


def test_a_session_that_switches_branches_bills_each_pr_for_its_own_slice(
    tenant_a, repository, now
):
    """Invariant 7. Twenty minutes on feature/x then two hours on feature/y:
    PR x gets twenty minutes, PR y gets two hours, neither gets both."""
    start = now - timedelta(hours=3)
    switch = start + timedelta(minutes=20)
    end = switch + timedelta(hours=2)

    session = make_session(tenant_a, start, end)
    make_interval(session, start, switch, branch="feature/x", seq=0)
    make_interval(session, switch, end, branch="feature/y", seq=1)

    pr_x = make_pr(tenant_a, repository, start, number=1, head_branch="feature/x",
                   commit_shas=[], external_id="PR_x")
    pr_y = make_pr(tenant_a, repository, start, number=2, head_branch="feature/y",
                   commit_shas=[], external_id="PR_y")

    assert link_pull_request(pr_x) == 1
    assert link_pull_request(pr_y) == 1

    link_x = SessionPRLink.objects.get(pull_request=pr_x)
    link_y = SessionPRLink.objects.get(pull_request=pr_y)

    assert (link_x.window_start, link_x.window_end) == (start, switch)
    assert (link_y.window_start, link_y.window_end) == (switch, end)
    assert link_x.window_end <= link_y.window_start, "the two slices overlap"
    assert link_x.method == link_y.method == SessionPRLink.Method.BRANCH
```

`make_pr` passes unknown kwargs through to `PullRequest.objects.create`, so
`external_id=` works; if `PullRequest` has no uniqueness on `external_id`, the
argument is harmless.

**Verify**: ladder test command → the new test passes (it should against
current code — the window clamping is already correct; this pins it). If it
fails, STOP and report the assertion that failed.

### Step 2: Postgres-level test — re-linking after the session moves on

Append:

```python
def test_relinking_after_a_later_interval_does_not_widen_the_earlier_slice(
    tenant_a, repository, now
):
    """A second interval on another branch must never grow the first PR's window."""
    start = now - timedelta(hours=3)
    switch = start + timedelta(minutes=20)
    session = make_session(tenant_a, start, start + timedelta(hours=3))
    make_interval(session, start, None, branch="feature/x", seq=0)
    pr_x = make_pr(tenant_a, repository, start, number=1, head_branch="feature/x",
                   commit_shas=[], external_id="PR_x")
    assert link_pull_request(pr_x) == 1
    open_window_end = SessionPRLink.objects.get(pull_request=pr_x).window_end

    # The developer switches branches; the open interval is closed at the switch.
    SessionInterval.objects.filter(session=session, seq=0).update(valid_to=switch)
    make_interval(session, switch, None, branch="feature/y", seq=1)

    assert link_pull_request(pr_x) == 1
    relinked = SessionPRLink.objects.get(pull_request=pr_x)
    assert relinked.window_end == switch
    assert relinked.window_end < open_window_end
```

**Verify**: ladder test command → passes.

### Step 3: ClickHouse-level test — cost lands on the right PR and sums to the session

Append to `backend/tests/test_analytics_mirrors.py` (it already imports
`link_pull_request`, `mirror_pr_links`, `mirror_session_intervals`, `Repository`,
`PullRequest`, `SessionInterval`, and rebinds the harness):

```python
def test_a_branch_switch_splits_the_sessions_cost_between_two_prs(ch, session, now):
    """Invariant 7 end to end: the ASOF join places each request on the
    interval that was active when it was billed, and the link windows keep
    each PR to its own slice. The two PR totals must sum to the session."""
    repository = Repository.objects.create(tenant=session.tenant, repo_key=REPO)
    start = now - timedelta(hours=3)
    switch = start + timedelta(minutes=20)
    end = switch + timedelta(hours=2)

    SessionInterval.objects.create(
        tenant=session.tenant, session=session, seq=0, repo_key=REPO,
        branch="feature/x", valid_from=start, valid_to=switch,
    )
    SessionInterval.objects.create(
        tenant=session.tenant, session=session, seq=1, repo_key=REPO,
        branch="feature/y", valid_from=switch, valid_to=end,
    )
    prs = {}
    for number, branch in ((1, "feature/x"), (2, "feature/y")):
        prs[number] = PullRequest.objects.create(
            external_id=f"PR_{number}", tenant=session.tenant, repository=repository,
            number=number, head_branch=branch, base_branch="main",
            state=PullRequest.State.OPEN, opened_at=start, commit_shas=[],
        )
        assert link_pull_request(prs[number]) == 1

    assert mirror_session_intervals(ch=ch.client, database=ch.database) >= 2
    assert mirror_pr_links(ch=ch.client, database=ch.database) == 2

    tenant_id = str(session.tenant.pk)
    ch.insert(
        "event_raw",
        [
            ch.event(tenant_id, session.session_id, start + timedelta(minutes=10), cost=1_000),
            ch.event(tenant_id, session.session_id, switch + timedelta(minutes=30), cost=2_000),
            ch.event(tenant_id, session.session_id, switch + timedelta(minutes=90), cost=3_000),
        ],
        EVENT_COLUMNS,
    )

    rows = ch.attributed(tenant_id)
    by_pr = {}
    for row in rows:
        by_pr[row["pr_number"]] = by_pr.get(row["pr_number"], 0) + row["cost_usd_derived_micros"]

    assert by_pr == {1: 1_000, 2: 5_000}
    assert sum(by_pr.values()) == 6_000
    assert {row["attribution"] for row in rows} == {"branch_inferred"}
```

Read the `session` fixture and `test_mirrored_intervals_drive_the_asof_join` in
the same file to confirm `mirror_session_intervals`'s signature and return value
before relying on `>= 2` (it may return the number of rows written, or take a
`minutes=` argument — match what the existing test does). `ch.event(...)` — read
`backend/tests/test_analytics_clickhouse.py:145-163` for its kwargs; it uses a
naive `ts` and the `session` fixture uses `timezone.now()`; if the existing
mirror test passes aware datetimes to `ch.event`, do the same.

**Verify**: mirror test command → all pass, including the new test. If the new
test fails on `by_pr`, record the actual dict in your report — that is the
product-level regression this plan exists to catch — and STOP.

### Step 4: Lint and full suite

**Verify**: `make lint` → `All checks passed!`; `make test` → all pass; run the
mirror tests explicitly with the ClickHouse env above and confirm they are not
skipped.

## Test plan

- Three new tests as above. Structural patterns: `test_audit_attribution_ladder.py`
  (Postgres), `test_analytics_mirrors.py::test_commit_match_survives_the_mirror_and_reaches_the_view`
  (ClickHouse end to end).
- Verification: the two test-file commands → all pass, 3 new; `make test` → all pass.

## Done criteria

- [ ] `make lint` exits 0
- [ ] `make test` exits 0
- [ ] `grep -c "def test_a_session_that_switches_branches\|def test_relinking_after_a_later_interval\|def test_a_branch_switch_splits" backend/tests/test_audit_attribution_ladder.py backend/tests/test_analytics_mirrors.py` totals 3
- [ ] Mirror tests ran against a real ClickHouse (no `SKIPPED ... need a real ClickHouse` in the output)
- [ ] No files outside the in-scope list are modified (`git status`)
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back (do not improvise) if:

- Any new test fails against current code — report the failing assertion and
  actual values; do not modify source to make it pass.
- `make_pr`/`make_session`/`make_interval` no longer have the signatures shown.
- `mirror_session_intervals` or `mirror_pr_links` cannot be called with
  `ch=ch.client, database=ch.database`.
- The ClickHouse harness skips (no reachable server) — fix the environment, not the test.

## Maintenance notes

- Plan 009 (tombstoning retracted links) must keep all three tests green; the
  ClickHouse test in particular will fail if a tombstone row is ever picked by
  `argMax`.
- If `_rule_window`'s grace/lookback defaults change, the `start`/`end` values
  here are well inside the defaults (14-day lookback per the existing tests), so
  the tests should not need adjusting.
- If the session-interval mirror ever switches to a watermark (see
  `plans/README.md`, REL-11), confirm `mirror_session_intervals(...)` in a test
  still copies rows created in the same second.
