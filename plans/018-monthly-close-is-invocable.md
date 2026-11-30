# Plan 018: A month can be closed — by schedule, by command and by an owner — and the effective attribution rules are visible

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/attribution/ backend/config/celery.py backend/analytics/urls.py backend/analytics/views.py backend/analytics/serializers.py backend/tests/test_attribution_periods.py web/src/views/SettingsView.vue web/src/api/queries.ts web/src/api/types.ts schema.yaml`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P2
- **Effort**: M
- **Risk**: MED — closing is irreversible by design (`_AppendOnly` refuses update/delete). A close fired on incomplete data locks in a wrong number; the lateness guard and dry-run exist to prevent exactly that.
- **Depends on**: none (plan 013, the `AttributionRuleSet.effective()` ordering fix, is recommended first because `close_period` calls `effective()`; not required)
- **Category**: direction
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

README lists "immutable monthly close" as shipped architecture, and
`backend/attribution/periods.py` delivers it: `close_period()` snapshots a
month's attributed facts into `ClosedPeriod` (+ ClickHouse `closed_period`/
`closed_period_fact`), `restate()` appends FOCUS-style reversal/re-entry pairs,
`ledger_total_micros()` reads the period as it stands. Both are tested. Nothing
calls them: no beat entry, no management command, no endpoint. Every historical
figure therefore restates forever, which is the difference between a dashboard
and a system of record — the thing the product's positioning promises a CFO.

After this plan: a beat task closes last month for every tenant on the 5th
(with a guard that refuses while sessions in that month are still open), an
operator can close or dry-run from the command line, an owner can close from
the API/UI with a dry-run preview, and the effective rule ladder — the central
claim of the product — can be read.

## Current state

- `backend/attribution/periods.py` — the machinery. Signatures:

```python
def period_bounds(period: date) -> tuple[date, date]            # :104
def is_closed(tenant, moment) -> bool                            # :112
def ensure_open(tenant, moment) -> None                          # :116  raises PeriodClosed
def read_snapshot(ch, tenant_id: str, period: date, database="tokenomics") -> list[SnapshotRow]  # :121
@transaction.atomic
def close_period(tenant, period, *, facts=None, ch=None, database="tokenomics", ruleset=None, closed_by=None) -> ClosedPeriod  # :143
@transaction.atomic
def restate(tenant, period, corrections, reason, *, ch=None, database="tokenomics", created_by=None, ruleset_version=None) -> list[Restatement]  # :238
def ledger_total_micros(closed: ClosedPeriod) -> int             # :326
```

`close_period` (`periods.py:143-181`): normalises `period` to day 1, calls
`ensure_open`, picks `ruleset or AttributionRuleSet.effective(tenant, <end of month>)`,
reads the snapshot from ClickHouse via `analytics.ch.write_client(database)`
when `facts is None`, creates the `ClosedPeriod` with `fact_digest`, `row_count`,
`cost_usd_derived_micros`, then mirrors to ClickHouse. Note the `database="tokenomics"`
default — pass `settings.CLICKHOUSE_DATABASE` explicitly from every new caller
(plan 011 fixes the literal elsewhere).

- `backend/attribution/models.py:318-350` `ClosedPeriod(_AppendOnly)`:
  `tenant, period (DateField), ruleset, ruleset_version, fact_digest, row_count, cost_usd_derived_micros, closed_at, closed_by`; unique on `(tenant, period)`; `ordering = ["-period"]`.
  `Restatement(_AppendOnly)` at `:352+`: `closed_period, seq, batch, kind, bucket, repo_key, pr_number, developer_id, team_id, amount_micros, reason, ruleset_version, created_by`.
  `AttributionRuleSet` at `:82-132`: `version, effective_from, backfill_from, note, created_by`, `ordered_rules()`, `effective(tenant, at)`. `AttributionRule` rows carry `position`, `method`, and a `grade` (`Grade` → `GRADE_CONFIDENCE` at `:46-56`); read the `AttributionRule` model in the same file for exact field names before serialising.
- `backend/tests/test_attribution_periods.py` — exercises `close_period`
  with `facts=_rows()`, `restate`, `ledger_total_micros`, `PeriodClosed`,
  `Immutable`; fixture `versions` derives v2/v3 with `derive(rules, effective_from=..., note=...)`.
- `backend/config/celery.py:21-121` — beat schedule dict; entries look like:

```python
    "reconcile-smoke": {
        "task": "analytics.tasks.reconcile_smoke",
        "schedule": crontab(hour="3", minute="30"),
    },
```

  and the file ends (`:113-121`) with a comment explaining that unscheduled
  no-op tasks are worse than absent ones — the new task must do real work.
- `backend/attribution/management/commands/` contains only `seed_attribution_rules.py` (read it for the command shape).
- `backend/attribution/tasks.py` exists (`mirror_attribution_runs`) — put the new task there, matching its decorator/queue style.
- `backend/analytics/urls.py` — org-scoped routes; `backend/analytics/views.py` has `TenantScopedView` with `self.window(request)` → `(window, scope)`; `SessionDetailView` (`:357-423`) is the exemplar for a detail view with role logic; `backend/analytics/serializers.py` holds `@extend_schema` serializers.
- `backend/ingest/models.py` — `SessionInterval` has `valid_from`/`valid_to` (null = open). The lateness guard reads these.
- `accounts/permissions.py` — `IsTenantOwner` gates the close (an owner action: it fixes what finance reports).
- SPA: `web/src/views/SettingsView.vue` (`AppPanel` sections at `:131,171,228,274`; `isOwner` computed at `:41`; mutation pattern `useUpdateDataPolicy`).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_attribution_periods.py backend/tests/test_period_close_surface.py backend/tests/test_tenant_isolation.py -q` | all pass |
| Command | `cd backend && DATABASE_URL=... CLICKHOUSE_HOST=localhost ../.venv/bin/python manage.py close_period --tenant <slug> --period 2026-07 --dry-run` | prints ledger total, exits 0, creates nothing |
| Full | `make test`, `make lint`, `make schema`, `make web-check`, `make check` | green |

## Scope

**In scope**:
- `backend/attribution/tasks.py` (beat task), `backend/attribution/close.py` (create — guard + orchestration), `backend/attribution/management/commands/close_period.py` (create)
- `backend/config/celery.py` (one beat entry)
- `backend/analytics/views.py`, `serializers.py`, `urls.py` (three endpoints), `schema.yaml`
- `backend/tests/test_period_close_surface.py` (create)
- `web/src/api/types.ts`, `queries.ts`, `web/src/views/SettingsView.vue` (Periods panel), `web/src/views/SettingsView.spec.ts` (extend)

**Out of scope**:
- `backend/attribution/periods.py` and `models.py` — the close/restate logic is correct and tested; only its *callers* are missing. If a change there seems necessary, STOP.
- Restatement endpoints — corrections stay operator-driven (`restate()` from a shell/command) in this plan; note it as deferred.
- `attribution/engine.py`, `vcs/matching.py`.

## Git workflow

- Branch: `advisor/018-monthly-close`
- Subjects e.g. `feat(attribution): schedule and expose monthly close`
- No AI attribution trailers; do not push unless instructed.

## Steps

### Step 1: The guard and orchestration — `backend/attribution/close.py`

```python
@dataclass(frozen=True)
class CloseCheck:
    period: date
    open_intervals: int          # SessionInterval rows with valid_to NULL and valid_from within the period
    late_sessions: int           # sessions whose last_seen_at is inside the period but created/last_seen within grace_days of now
    already_closed: bool
    ledger_preview_micros: int   # sum of the snapshot that would be signed

def check(tenant, period, *, grace_days: int = 5, ch=None, database=None) -> CloseCheck
def close(tenant, period, *, force: bool = False, grace_days: int = 5, closed_by=None, ch=None, database=None) -> ClosedPeriod
```

`check` reads the snapshot with `periods.read_snapshot` (pass
`database or settings.CLICKHOUSE_DATABASE`) and counts open/late intervals via
`ingest.models.SessionInterval`. `close` refuses (raise a new
`CloseRefused(CloseCheck)` exception) when `open_intervals > 0` or
`late_sessions > 0` unless `force=True`, and when `already_closed`. It then
calls `periods.close_period(tenant, period, ch=ch, database=..., closed_by=closed_by)`.
`grace_days` default comes from a new setting `ATTRIBUTION_CLOSE_GRACE_DAYS = env.int(..., default=5)` in `config/settings/base.py` — add it next to the other `ATTRIBUTION_*`/`ANALYTICS_*` settings and to `.env.example` (one line).

Docstring: why a guard (laptops asleep upload late; a close on the 1st locks
in an undercount), why grace is days not hours, why `force` exists (an operator
closing a dead tenant).

**Verify**: `make lint`.

### Step 2: Beat task

In `backend/attribution/tasks.py` add `close_previous_period()` (Celery task,
same decorator style as the file's existing task): for every `Tenant`, compute
`period = period_start(today) - 1 month` (use `periods.next_period` inverse:
`(period_start(today) - timedelta(days=1)).replace(day=1)`), skip if
`is_closed`, call `close.close(tenant, period)` and log
`CloseRefused` at WARNING with the `CloseCheck` fields (never raise — one
tenant's late laptop must not stop the others). Return `{"closed": n, "refused": m}`.

`backend/config/celery.py` — add after `reconcile-smoke`:

```python
    # Finance wants a number that stops moving. The 5th gives sleeping laptops
    # a working week to upload; close.py refuses while any interval in the
    # month is still open, so a refused tenant is retried the next day.
    "close-previous-period": {
        "task": "attribution.tasks.close_previous_period",
        "schedule": crontab(day_of_month="5-12", hour="4", minute="15"),
    },
```

(`5-12` so a refusal on the 5th is retried daily for a week.)

**Verify**: `make lint`; a unit test in Step 5 drives the task with `facts` stubbed.

### Step 3: Management command — `close_period.py`

`manage.py close_period --tenant <slug> --period YYYY-MM [--dry-run] [--force] [--grace-days N]`.
`--dry-run` prints the `CloseCheck` (open intervals, late sessions, ledger
preview in USD with 6 decimals from micros) and exits 0 without writing.
Without `--dry-run`, calls `close.close(...)`; on `CloseRefused` print the
check and exit 1. Model the argument parsing on `analytics/management/commands/reconcile_smoke.py`.

**Verify**: run with `--dry-run` against a seeded tenant (`make demo` seeds `demo`) → prints and exits 0; `ClosedPeriod.objects.count()` unchanged.

### Step 4: Endpoints

In `backend/analytics/views.py` (routes in `analytics/urls.py`):

- `GET periods` (`[HasTenantAccess]`): `{"periods": [{period: "2026-07", closed_at, closed_by, ruleset_version, row_count, cost_usd_derived_micros: Metric envelope, ledger_total_micros: Metric envelope, restatements: n}]}` ordered newest first; plus `"next_closable": {"period": "2026-08", "check": CloseCheck fields}` from `close.check`.
- `POST periods/<str:period>/close` (`[HasTenantAccess, IsTenantOwner]`, `throttle_scope="settings_write"`): body `{"dry_run": bool, "force": bool}`; `period` is `YYYY-MM` (validate; 400 otherwise). Dry run → 200 with the `CloseCheck`. Real → 201 with the closed period row; `CloseRefused` → 409 with the check; `PeriodClosed` → 409.
- `GET attribution/rules` (`[HasTenantAccess]`): the effective ruleset now — `{"version", "effective_from", "note", "rules": [{position, method, grade, confidence}]}` using `AttributionRuleSet.effective(request.tenant)` and `GRADE_CONFIDENCE`.

Serializers in `analytics/serializers.py`. Then `make schema` (revert the `- ht` hunk if present).

**Verify**: isolation sweep lists `periods`, `period-close`, `attribution-rules`.

### Step 5: Tests — `backend/tests/test_period_close_surface.py`

Pattern: `test_attribution_periods.py` (uses `facts=_rows()` to avoid
ClickHouse) and `test_session_panel_view.py` (client/roles). Monkeypatch
`attribution.close.periods.read_snapshot` to return `_rows()` so no ClickHouse
is needed for the view tests; add one `clickhouse`-marked round trip if the
harness makes it cheap (optional).

Cases:
1. `check` reports open intervals and refuses; `force=True` closes.
2. beat task closes the previous month for two tenants and logs a refusal for a third without raising.
3. command `--dry-run` writes nothing (use `call_command` with `stdout=StringIO`).
4. `GET periods` lists a closed period with `ledger_total_micros` reflecting a restatement.
5. `POST close` as admin → 403; as owner dry-run → 200 no row; owner real → 201; second close → 409.
6. `GET attribution/rules` returns positions/grades/confidences matching `GRADE_CONFIDENCE`.
7. foreign tenant → 404 on all three (sweep covers GET; assert POST explicitly).

**Verify**: the pytest command above → all pass.

### Step 6: SPA Periods panel

`web/src/api/types.ts`/`queries.ts`: `usePeriods(slug)`, `useClosePeriod(slug)`
(POST with `{dry_run, force}`), `useAttributionRules(slug)`. In
`SettingsView.vue` add an `AppPanel` "Closed periods" after the Reconciliation
panel: a table of periods (period, closed at/by, ruleset version, signed total
and current ledger total via `MetricValue`, restatement count), and for
`next_closable` an owner-only row showing the check (open intervals, late
sessions, preview) with **Preview** (dry-run → show result) and **Close**
buttons; disable Close and explain when the check refuses. A collapsible
"Attribution rules" panel listing the effective ladder. Extend
`SettingsView.spec.ts`: renders periods; Close button hidden for non-owners.

**Verify**: `make web-check`.

### Step 7: Gate

**Verify**: `make check` → green.

## Test plan

- `backend/tests/test_period_close_surface.py` — 7 cases above.
- Existing `test_attribution_periods.py` must remain untouched and green.
- Web: `SettingsView.spec.ts` additions.

## Done criteria

- [ ] `make check` exits 0
- [ ] `grep -n "close-previous-period" backend/config/celery.py` matches
- [ ] `manage.py close_period --help` exits 0
- [ ] `schema.yaml` contains `/periods`, `/periods/{period}/close`, `/attribution/rules`
- [ ] `... pytest backend/tests/test_period_close_surface.py -q` → 7 passed
- [ ] No files outside the in-scope list are modified
- [ ] `plans/README.md` status row updated

## STOP conditions

- `periods.py` signatures differ from the excerpts.
- `SessionInterval` has no `valid_to`/`valid_from` fields (the guard's assumption).
- `AttributionRule` lacks a grade/confidence field to render.
- The beat-task queue routing in `attribution/tasks.py` requires a queue not consumed by the compose `worker` command (`-Q default,vcs,identity,backfill`) — use `default`.

## Maintenance notes

- Plan 024 (audit trail) must record closes (who, when, digest).
- Restatement UI is deferred; `restate()` remains callable from a shell. A future endpoint should reuse `Correction` and require an owner plus a reason.
- If retention (`tenants/retention.py`) ever deletes facts inside a closed period, the `fact_digest` still proves what was signed; document that in the retention doc when it lands.
- Reviewer: the guard must never be bypassable from the beat task; only the command/endpoint expose `force`.
