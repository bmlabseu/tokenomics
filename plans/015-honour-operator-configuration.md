# Plan 015: Every ClickHouse writer honours `CLICKHOUSE_DATABASE`, the documented OTLP knobs actually apply, and writer replicas cannot share an identity

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/otlp/management/commands/otlp_writer.py backend/otlp/views.py backend/otlp/queue.py backend/ingest/tasks.py backend/identity/tasks.py backend/vcs/tasks.py backend/attribution/tasks.py backend/attribution/periods.py backend/analytics/tasks.py backend/analytics/restate.py backend/analytics/ch_migrations.py backend/config/settings/base.py docker-compose.yml .github/workflows/ci.yml`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none (independent of plan 012; if both are in flight, land 012 first to avoid a merge conflict in `otlp_writer.py`)
- **Category**: bug
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

Three operator-facing settings are advertised and silently ignored:

1. `CLICKHOUSE_DATABASE` is honoured by the read path
   (`analytics/guard.py`, `analytics/ch.py`) but the writer and five
   beat-scheduled mirror tasks default to the literal `"tokenomics"`. Any deployment
   that sets the variable to anything else — a staging stack on a shared
   ClickHouse, a per-customer database — writes into `tokenomics` and reads from the
   configured database. The symptom is an empty dashboard with `200` on every
   export and no error anywhere. The repo has already fixed this bug class once
   (`analytics/tasks.py:rollup_pr_daily`) and has a test pinning it; the other
   sites were missed.
2. `OTLP_QUEUE_MAX_DEPTH`, `OTLP_MAX_BODY_BYTES` and
   `OTLP_MAX_DECOMPRESSED_BYTES` are read from the environment into settings
   and used by nothing; the receiver and queue use module literals. During an
   incident the one lever an operator has — raise the shed threshold while the
   writer catches up — does nothing, and the setting's presence says it works.
3. Both writer services take their consumer name from a single environment
   variable with a fixed default, so `docker compose up --scale otlp-writer=2`
   runs two processes claiming the same consumer identity; `XAUTOCLAIM` then
   hands one process the entries the other is holding mid-batch and both
   insert them.

After this plan: the literal `"tokenomics"` exists only in `clickhouse/migrations/`;
the three OTLP settings are what the code enforces, with a test each; the
writer's `--consumer` defaults to the container hostname and refuses to start
if another live writer already holds that name; CI greps for regressions.

## Current state

### (a) Database literal

Every non-test site (`grep -rn 'database="tokenomics"\|database: str = "tokenomics"' backend --include='*.py' | grep -v /tests/`):

```
backend/identity/tasks.py:55:def mirror_accounts(ch=None, database: str = "tokenomics") -> int:
backend/identity/tasks.py:84:def mirror_enrollments(ch=None, database: str = "tokenomics") -> int:
backend/ingest/tasks.py:65:def _insert(rows: list[list], ch=None, database: str = "tokenomics") -> int:
backend/ingest/tasks.py:80:def mirror_session_intervals(minutes: int | None = None, ch=None, database: str = "tokenomics") -> int:
backend/ingest/tasks.py:107:def close_stale_sessions(ch=None, database: str = "tokenomics") -> int:
backend/otlp/management/commands/otlp_writer.py:171:            database="tokenomics",
backend/vcs/tasks.py:203:def mirror_pr_links(minutes: int | None = None, ch=None, database: str = "tokenomics") -> int:
backend/attribution/tasks.py:32:def mirror_attribution_runs(minutes: int | None = None, ch=None, database: str = "tokenomics") -> int:
backend/attribution/periods.py:122:def read_snapshot(ch, tenant_id: str, period: date, database: str = "tokenomics") -> list[SnapshotRow]:
backend/attribution/periods.py:151:    database: str = "tokenomics",
backend/attribution/periods.py:251:    database: str = "tokenomics",
backend/analytics/tasks.py:257:def rebuild(ch, tenant_id: str, start: date, end: date, database: str = "tokenomics") -> None:
backend/analytics/restate.py:30:    tenant_id: str, developer_id: str, mode: str, *, database: str = "tokenomics"
backend/analytics/restate.py:72:def rebuild_rollups(tenant_id: str, *, database: str = "tokenomics") -> None:
backend/analytics/restate.py:95:def _measured_range(ch, tenant_id: str, *, database: str = "tokenomics"):
backend/analytics/restate.py:115:def restate_metric_origin(*, database: str = "tokenomics") -> int:
backend/analytics/restate.py:173:def restate_tenant(tenant_id: str, *, database: str = "tokenomics") -> int:
backend/analytics/ch_migrations.py:89:    def __init__(self, ch, database: str = "tokenomics") -> None:
```

The writer's client, `backend/otlp/management/commands/otlp_writer.py:166-181`:

```python
        ch = clickhouse_connect.get_client(
            host=settings.CLICKHOUSE_HOST,
            port=settings.CLICKHOUSE_PORT,
            username=settings.CLICKHOUSE_USER,
            password=settings.CLICKHOUSE_PASSWORD,
            database="tokenomics",
            ...
```

The correct pattern, already in the repo — `backend/analytics/tasks.py:280-291` (`rollup_pr_daily`):

```python
    # Resolved once, to a real value, rather than left as None and passed
    # through: write_client(database=None) falls back to settings on its own,
    # but rebuild()'s SQL templates format {db} into the query text itself, so
    # a client connected to one database with a query that still names a
    # different one targets whichever name the SQL says, not wherever the
    # client actually points. A default of "tokenomics" here once silently coincided
    # with settings in every deployment that had ever been tested, and stopped
    # coinciding the moment a deployment did not -- the same shape of bug
    # already found in otlp_writer for the same reason.
    resolved = database or settings.CLICKHOUSE_DATABASE
    ch = write_client(database=resolved)
```

and the test that pins it, `backend/tests/test_smoke_deploy.py:268-300`
(`test_rollup_pr_daily_follows_settings_when_no_database_is_given`): it sets
`settings.CLICKHOUSE_DATABASE = demo_store.database` (a throwaway database from
the ClickHouse harness), calls the task with **no** database argument, and
asserts the rows landed in the throwaway database — the only assertion that
discriminates, because a real `tokenomics` database exists on the shared test server.

The write-side client, `backend/analytics/ch.py:14-21`:

```python
def write_client(database: str | None = None):
    return clickhouse_connect.get_client(
        host=settings.CLICKHOUSE_HOST,
        port=settings.CLICKHOUSE_PORT,
        username=settings.CLICKHOUSE_USER,
        password=settings.CLICKHOUSE_PASSWORD,
        database=database or settings.CLICKHOUSE_DATABASE,
    )
```

Important nuance: several tasks both pass `database=` to `ch.insert(...)` **and**
call `write_client()` with no argument (e.g. `backend/ingest/tasks.py:65-76`):

```python
def _insert(rows: list[list], ch=None, database: str = "tokenomics") -> int:
    if not rows:
        return 0
    ch = ch or write_client()
    for start in range(0, len(rows), BATCH):
        ch.insert(
            "session_interval",
            rows[start : start + BATCH],
            column_names=COLUMNS,
            database=database,
        )
```

so today the client points at `settings.CLICKHOUSE_DATABASE` while the insert
names `tokenomics` explicitly — the explicit name wins.

### (b) Dead settings

`backend/config/settings/base.py:286-291`:

```python
# Depth at which the OTLP receiver starts shedding with 503 + Retry-After.
# The exporter retries, so laptops hold their own buffer rather than us
# losing data silently.
OTLP_QUEUE_MAX_DEPTH = env.int("OTLP_QUEUE_MAX_DEPTH", default=2_000_000)
OTLP_MAX_BODY_BYTES = env.int("OTLP_MAX_BODY_BYTES", default=4 * 1024 * 1024)
OTLP_MAX_DECOMPRESSED_BYTES = env.int("OTLP_MAX_DECOMPRESSED_BYTES", default=32 * 1024 * 1024)
```

Nothing imports them. The receiver, `backend/otlp/views.py:33-37`:

```python
# An OTLP export from one CLI session is kilobytes. This ceiling is three orders
# of magnitude above the realistic maximum and exists only to stop a malformed
# or hostile client from buying unbounded memory with one request.
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024
```

used at `views.py:65-71` (`_read_body`) and inside `_decompress`. The queue,
`backend/otlp/queue.py:22-26` and `59-70`:

```python
MAX_STREAM_DEPTH = 2_000_000
...
    depth = await redis.xlen(stream)
    if depth > MAX_STREAM_DEPTH:
        raise QueueFull(f"{stream} depth {depth}")

    await redis.xadd(
        stream,
        {"batch": json.dumps(records, separators=(",", ":")).encode()},
        maxlen=MAX_STREAM_DEPTH,
        approximate=True,
    )
```

Existing tests of these limits: `backend/tests/test_otlp_receiver_boundary.py`
(size ceiling, decompression bomb) — read it; it imports the constants from
`otlp.views` and must keep passing.

### (c) Consumer identity

`docker-compose.yml:151` and `:166`:

```yaml
    command: python manage.py otlp_writer --stream events --consumer ${OTLP_WRITER_CONSUMER:-writer-1}
...
    command: python manage.py otlp_writer --stream metrics --consumer ${OTLP_METRICS_CONSUMER:-metrics-1}
```

`backend/otlp/management/commands/otlp_writer.py:149-151`:

```python
    def add_arguments(self, parser):
        parser.add_argument("--stream", choices=["events", "metrics"], required=True)
        parser.add_argument("--consumer", required=True)
```

and the module docstring already recommends `--consumer $HOSTNAME`
(`otlp_writer.py:5`). Reclaim, `otlp_writer.py:270-293`, uses
`XAUTOCLAIM ... min_idle_time=CLAIM_MIN_IDLE_MS` (60 s): two processes with one
name each see the other's pending entries as their own idle backlog.

Repo conventions: why-comments; sentence test names; ClickHouse tests reuse the
harness in `backend/tests/test_analytics_clickhouse.py` by module-level
rebinding (`ch_conn = harness.ch_conn; ch_server = harness.ch_server; ch = harness.ch`)
plus `pytestmark = pytest.mark.clickhouse`; `test_smoke_deploy.py` uses a
`demo_store` fixture — read how it is built there and reuse it. No new
dependencies.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up` | healthy |
| Targeted tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_smoke_deploy.py backend/tests/test_otlp_receiver_boundary.py backend/tests/test_operator_configuration.py -q` | all pass |
| Full suite | `make test` | pass |
| Lint | `make lint` | clean |
| Grep guard | `grep -rn 'database="tokenomics"\|database: str = "tokenomics"' backend --include='*.py'` | no output |

## Scope

**In scope** (the only files you should modify):
- `backend/otlp/management/commands/otlp_writer.py` (database + consumer default + registration)
- `backend/otlp/views.py`, `backend/otlp/queue.py` (read limits from settings)
- `backend/ingest/tasks.py`, `backend/identity/tasks.py`, `backend/vcs/tasks.py`, `backend/attribution/tasks.py`, `backend/attribution/periods.py`, `backend/analytics/tasks.py` (`rebuild` default only), `backend/analytics/restate.py`, `backend/analytics/ch_migrations.py`
- `docker-compose.yml` (writer `command` lines only)
- `.github/workflows/ci.yml` (one grep step in the `lint` job)
- `backend/tests/test_operator_configuration.py` (create); `backend/tests/test_smoke_deploy.py` (append one test)

**Out of scope**:
- `backend/analytics/guard.py`, `backend/analytics/ch.py` — already correct.
- `clickhouse/migrations/*.sql` — `tokenomics.` in DDL is intentional; the migration runner receives the database name.
- The rest of `docker-compose.yml` (published ports, Redis memory) — separate findings.
- Retry/dead-letter logic in the writer — plan 012.
- `backend/tests/agent_e2e/` — unaffected.

## Git workflow

- Branch: `advisor/015-honour-operator-configuration`
- One commit per step (a, b, c, CI guard); conventional subjects, e.g. `fix(otlp): read the ClickHouse database from settings everywhere that writes`.
- No AI attribution trailers. Do NOT push or open a PR unless instructed.

## Steps

### Step 1: Write the failing database test first

Append to `backend/tests/test_smoke_deploy.py`, modelled on
`test_rollup_pr_daily_follows_settings_when_no_database_is_given`, one
parametrised test that calls each beat-scheduled mirror task **with no
`database` argument** after `settings.CLICKHOUSE_DATABASE = demo_store.database`,
seeds the minimum Postgres rows each needs (read each task to see what it
iterates: `SessionInterval` for `ingest.tasks.mirror_session_intervals`,
`Account` for `identity.tasks.mirror_accounts`, `TeamUser`/enrollment for
`mirror_enrollments`, `SessionPRLink` for `vcs.tasks.mirror_pr_links`,
`AttributionRun` for `attribution.tasks.mirror_attribution_runs`), and asserts
`demo_store.rows("SELECT count() AS n FROM <table>")` (the harness's `rows`
helper — check its exact name/signature in `test_analytics_clickhouse.py`)
is ≥ 1 in the throwaway database. Name:
`test_every_mirror_task_follows_settings_when_no_database_is_given`.

**Verify**: run it → it FAILS for every task (rows landed in `tokenomics`, not the throwaway DB). That failure is the finding.

### Step 2: Replace the literal defaults

For each function in list (a): change the default to `database: str | None = None`
and resolve at entry with `resolved = database or settings.CLICKHOUSE_DATABASE`
(import `settings` where missing), then pass `resolved` everywhere the old
parameter was used — including into `write_client(database=resolved)` so the
client and the insert agree. In `otlp_writer.py:171` use
`database=settings.CLICKHOUSE_DATABASE`. In `ch_migrations.Runner.__init__`
default to `None` and resolve the same way (check its callers:
`backend/analytics/management/commands/ch_migrate.py` and the test harness pass
an explicit database — keep those working). Copy the why-comment from
`rollup_pr_daily` once, at the writer, and reference it from the others with a
one-line comment rather than repeating the paragraph.

**Verify**: `grep -rn 'database="tokenomics"\|database: str = "tokenomics"' backend --include='*.py'` → no output; Step 1's test → passes.

### Step 3: Make the OTLP limits read settings

- `otlp/views.py`: replace the two literals with
  `MAX_BODY_BYTES = settings.OTLP_MAX_BODY_BYTES` and
  `MAX_DECOMPRESSED_BYTES = settings.OTLP_MAX_DECOMPRESSED_BYTES` (module
  import time is fine — settings are loaded before views import; keep the
  existing why-comment and add one line: "operator-tunable; see settings").
  Because `test_otlp_receiver_boundary.py` imports these names, keep the names.
- `otlp/queue.py`: replace `MAX_STREAM_DEPTH` uses in `publish` with a
  per-call read `settings.OTLP_QUEUE_MAX_DEPTH` (cheap attribute access; lets
  an operator change it with a restart-free `override_settings` in tests and
  keeps the receiver honest if settings are reloaded). Keep the constant name
  as a re-export only if a test imports it (grep `MAX_STREAM_DEPTH backend/tests`).
- Drop the `maxlen=` from `xadd`? **No** — out of scope (REL-06 in the audit);
  leave `maxlen=settings.OTLP_QUEUE_MAX_DEPTH`.

Create `backend/tests/test_operator_configuration.py` with:
- `test_the_body_limit_is_the_configured_one` — `override_settings(OTLP_MAX_BODY_BYTES=10)` + `importlib.reload(otlp.views)` (or monkeypatch the module attribute and call `_read_body` with a fake request of 11 bytes — mirror how `test_otlp_receiver_boundary.py` builds requests) → `None` returned.
- `test_the_decompressed_limit_is_the_configured_one` — same for gzip payload above a tiny `OTLP_MAX_DECOMPRESSED_BYTES`.
- `test_the_queue_sheds_at_the_configured_depth` — `override_settings(OTLP_QUEUE_MAX_DEPTH=1)`, fake the async Redis client (`monkeypatch.setattr(queue, "client", lambda: fake)` with `xlen` returning 2) → `QueueFull` raised; with `xlen` returning 0 → `xadd` called with `maxlen=1`. Use `pytest.mark.asyncio` (pytest-asyncio is installed).

**Verify**: `.venv/bin/pytest backend/tests/test_operator_configuration.py backend/tests/test_otlp_receiver_boundary.py -q` (with the env from the commands table) → all pass.

### Step 4: Unique writer identity

- `otlp_writer.py`: make `--consumer` optional, `default=socket.gethostname()`.
- At startup, before the read loop, register the identity:
  `SET otlp:writer:<stream>:<consumer> <pid> NX EX 120` and refresh it every
  loop iteration (`EXPIRE`); if `NX` fails, `raise CommandError(f"consumer {consumer} on {stream} is already live; pass a unique --consumer")`.
  Why-comment: two processes with one name steal each other's in-flight
  batches through `XAUTOCLAIM` and double-insert. On shutdown `DEL` the key.
- `docker-compose.yml`: change both writer commands to omit `--consumer`
  (hostname default); keep `${OTLP_WRITER_CONSUMER:+--consumer $OTLP_WRITER_CONSUMER}`-style
  override only if compose's interpolation supports it cleanly — otherwise drop
  the variables and note in the file comment that `--consumer` may be set via
  `command:` overrides.
- Add to `test_operator_configuration.py` (real Redis via the
  `test_writer_bootstrap.py` fixture pattern):
  `test_a_second_writer_with_the_same_name_is_refused` — call the registration
  helper twice with the same name → second raises `CommandError`; and
  `test_registration_is_released_on_shutdown`.

**Verify**: `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --scale otlp-writer=2 otlp-writer` → `docker compose ps` shows both replicas `Up` (different hostnames → different names); `docker compose logs otlp-writer | grep -c "already live"` → `0`.

### Step 5: CI guard

In `.github/workflows/ci.yml`, `lint` job, add a step after ruff:

```yaml
      # The ClickHouse database name is operator configuration. A literal
      # default coincides with settings in every deployment that has ever been
      # tested and silently diverges in the first one that is not.
      - name: No hardcoded ClickHouse database outside migrations
        run: |
          ! grep -rn 'database="tokenomics"\|database: str = "tokenomics"' backend --include='*.py'
```

**Verify**: `python3 -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"` (use `.venv/bin/python` if PyYAML is there; otherwise `ruby -ryaml -e 'YAML.load_file(".github/workflows/ci.yml")'`) → no error; run the grep locally → exit 1 from the negated grep means clean (the `!` inverts).

### Step 6: Gates

**Verify**: `make lint` → clean; `make test` → pass.

## Test plan

- `backend/tests/test_smoke_deploy.py`: `test_every_mirror_task_follows_settings_when_no_database_is_given` (ClickHouse-marked, Postgres-backed).
- `backend/tests/test_operator_configuration.py`: five tests listed in Steps 3–4.
- Existing: `test_otlp_receiver_boundary.py`, `test_writer_bootstrap.py`, `test_rollup_pr_daily_follows_settings_when_no_database_is_given` unchanged and passing.

## Done criteria

- [ ] `make lint` exits 0; the new CI grep step passes locally
- [ ] `make test` exits 0 with the new tests present
- [ ] `grep -rn 'database="tokenomics"\|database: str = "tokenomics"' backend --include='*.py'` → empty
- [ ] `grep -n "OTLP_MAX_BODY_BYTES\|OTLP_MAX_DECOMPRESSED_BYTES" backend/otlp/views.py` → 2 lines; `grep -n "OTLP_QUEUE_MAX_DEPTH" backend/otlp/queue.py` → ≥ 1 line
- [ ] `docker compose ... --scale otlp-writer=2` runs two replicas without "already live"
- [ ] No files outside the in-scope list modified; `plans/README.md` updated

## STOP conditions

- Excerpts in "Current state" do not match the live code.
- The ClickHouse harness fixture used by `test_smoke_deploy.py` (`demo_store`) cannot be reused for the mirror tasks without changing the harness.
- Compose interpolation cannot express "omit the flag unless the variable is set" and the fallback (always hostname) would break a documented deployment that relies on `OTLP_WRITER_CONSUMER` — report before removing the variables.
- Any test in `backend/tests/agent_e2e/` starts failing (they monkeypatch `otlp.views.queue.publish`; a signature change there is out of scope).

## Maintenance notes

- Plan 012 rewrites the writer's flush loop; if it lands first, re-apply
  Step 2's one-line change to the client construction and Step 4's
  registration in the new loop.
- New mirror tasks must follow the `resolved = database or settings.CLICKHOUSE_DATABASE`
  pattern; the CI grep only catches the literal spelling, so a reviewer should
  check any new `database=` parameter.
- The consumer registration TTL (120 s) must exceed the loop's longest blocking
  call (`xreadgroup block=1000` plus a flush); if plan 012 introduces sleeps
  up to 30 s, the refresh must happen inside the backoff loop too.
