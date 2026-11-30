# Plan 012: The ClickHouse writer waits out an outage and dead-letters only the rows ClickHouse actually refuses

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/otlp/management/commands/otlp_writer.py backend/otlp/queue.py backend/tests/test_writer_flush_failures.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED
- **Depends on**: none (plan 013 makes the new counters visible, but this plan works without it)
- **Category**: bug
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

The writer (`backend/otlp/management/commands/otlp_writer.py`) drains the Redis
ingest stream into ClickHouse. When an insert fails it retries after one second,
and after three failures it acknowledges and **drops the entire buffer** as a
"poison batch". Three seconds is shorter than a ClickHouse restart, a version
upgrade, a `max_memory_usage` rejection under merge pressure, or the 60 s
`send_receive_timeout` on one large insert — all routine. Worse, while the
retry loop is spinning the writer keeps reading new stream entries into the
same buffer, so the amount dropped grows with the length of the outage, and it
repeats every ~3 s for as long as ClickHouse is unavailable.

The data being dropped is billing-grade telemetry the receiver has already
answered `200` for; the laptop's exporter has deleted its copy. Only a
`logger.error` line records the loss. CLAUDE.md invariant 13 says failures must
be retryable, never silent: this path is neither.

The dead-letter *principle* — a batch ClickHouse persistently refuses must not
hold the consumer group's head forever — is a documented tradeoff and stays.
The defect is that the writer cannot tell "ClickHouse is down" from "ClickHouse
refuses these rows", and it treats both as the latter after three seconds.

After this plan: a transport/server-unavailable failure backs off exponentially
for up to 30 minutes without dropping anything and without consuming more
entries; a genuine rejection is bisected down to the offending rows, which go
to a bounded `otlp:dead:<stream>` Redis stream with the error text, and only
those rows are acknowledged.

## Current state

Files:

- `backend/otlp/management/commands/otlp_writer.py` — the writer. Constants at the top, the read/flush loop in `Command.handle`, the insert in `Command._flush`.
- `backend/otlp/queue.py` — stream names (`STREAM_EVENTS = "otlp:events"`, `STREAM_METRICS = "otlp:metrics"`), `CONSUMER_GROUP = "writer"`, and the receiver-side `publish`.
- `backend/tests/test_writer_row_types.py` — how the writer is unit-tested without Redis or ClickHouse (the `_no_db` autouse fixture stubs `enrich_event`).
- `backend/tests/test_writer_bootstrap.py` — how tests talk to a real Redis (`redis.from_url(settings.REDIS_URL)`, skip when unreachable, delete the streams before and after).

The threshold and its rationale, `backend/otlp/management/commands/otlp_writer.py:56-60`:

```python
# How many times one batch may fail to insert before it is dead-lettered. A
# poison batch (persistently refused by ClickHouse) must not hold the consumer
# group's head forever: losing it loudly loses N rows; stalling loses N rows
# plus everything after them, invisibly.
MAX_INSERT_ATTEMPTS = 3
```

The retry loop, `backend/otlp/management/commands/otlp_writer.py:228-260`:

```python
            expired = time.monotonic() >= deadline
            if buffer and (len(buffer) >= TARGET_ROWS or expired):
                try:
                    self._flush(ch, options["stream"], buffer)
                except Exception:
                    attempts += 1
                    if attempts >= MAX_INSERT_ATTEMPTS:
                        # A poison batch: dead-letter it loudly rather than
                        # letting it hold every subsequent batch hostage.
                        logger.error(
                            "Dead-lettering %d %s rows after %d failed inserts",
                            len(buffer),
                            options["stream"],
                            attempts,
                        )
                        redis_client.xack(stream, CONSUMER_GROUP, *pending_ids)
                        buffer.clear()
                        pending_ids.clear()
                        attempts = 0
                    else:
                        # Leave the batch unacked so it is redelivered. Sleep
                        # briefly so a persistent outage does not spin on the
                        # same insert without bound.
                        time.sleep(1.0)
                    continue
                # Ack only after the insert returns. ...
                redis_client.xack(stream, CONSUMER_GROUP, *pending_ids)
                buffer.clear()
                pending_ids.clear()
                attempts = 0
```

Note the `continue` after `time.sleep(1.0)`: control returns to the top of the
`while self.running:` loop (line 196), which calls `xreadgroup` again (line 211)
and appends more entries to the same `buffer` before the next flush attempt.

The insert itself, `backend/otlp/management/commands/otlp_writer.py:295-324`:

```python
    def _flush(self, ch, kind: str, rows: list[dict]) -> None:
        if kind == "events":
            table, columns, build = "event_raw", EVENT_COLUMNS, self._event_row
        else:
            table, columns, build = "metric_raw", METRIC_COLUMNS, self._metric_row
        ...
        built: list[list] = []
        skipped = 0
        for row in rows:
            try:
                built.append(build(row))
            except Exception:
                skipped += 1
                logger.exception("Dropping undecodable %s row", kind)
        ...
        try:
            ch.insert(table, built, column_names=columns)
        except Exception:
            logger.exception("ClickHouse insert failed for %d rows", len(built))
            # Re-raise so the entries stay unacked and are redelivered. Silently
            # dropping here would be invisible data loss.
            raise
```

The shutdown flush has no retry at all, `backend/otlp/management/commands/otlp_writer.py:265-267`:

```python
        if buffer:
            self._flush(ch, options["stream"], buffer)
            redis_client.xack(stream, CONSUMER_GROUP, *pending_ids)
```

If that `_flush` raises, the process exits with a traceback and the entries
stay unacked (which is the safe outcome — they are reclaimed by
`_reclaim` on the next start). The only defect there is the traceback and the
lack of a bounded retry.

The ClickHouse client is `clickhouse-connect` **1.7.1**
(`.venv/bin/python -c "import importlib.metadata as m; print(m.version('clickhouse-connect'))"`).
Its exception classes (`.venv/lib/python3.13/site-packages/clickhouse_connect/driver/exceptions.py:44-113`):

```python
class ClickHouseError(Exception): ...
class Error(ClickHouseError):
    """`code` is the numeric ClickHouse server error code when known, `name` the symbolic
    name. Both are None when unavailable, e.g. transport errors or suppressed error detail."""
    def __init__(self, *args, code: int | None = None, name: str | None = None): ...
class InterfaceError(Error): ...
class DatabaseError(Error): ...
class DataError(DatabaseError): ...
class OperationalError(DatabaseError): ...
class ProgrammingError(DatabaseError): ...
```

How the driver chooses between them (verified in this installed version):

- A transport failure — connection refused, DNS, read timeout, remote close
  that survives the driver's own small retry — is raised as
  `OperationalError(...)` **with `code=None`** from
  `clickhouse_connect/driver/_backend/http_sync.py:352-354`.
- An HTTP error response from the server is built by `build_http_error` in
  `clickhouse_connect/driver/_backend/httpcommon.py:79-111`, which sets
  `code` from the `X-ClickHouse-Exception-Code` header and `name` from the
  body, and picks `OperationalError if retried else DatabaseError` (line 110).

So the discriminator is **`getattr(exc, "code", None)`**, not the class alone:
a `DatabaseError` with a code is the server rejecting the request; anything
with `code is None` (and any non-ClickHouse exception, e.g. `redis` errors) is
"cannot reach or cannot complete". Some server codes are also transient:

| code | name | meaning |
|---|---|---|
| 159 | TIMEOUT_EXCEEDED | server-side query timeout |
| 202 | TOO_MANY_SIMULTANEOUS_QUERIES | overloaded |
| 209 | SOCKET_TIMEOUT | |
| 210 | NETWORK_ERROR | |
| 241 | MEMORY_LIMIT_EXCEEDED | usually merge pressure, clears |
| 252 | TOO_MANY_PARTS | inserts too small/too fast, clears |
| 236 | ABORTED | server shutting down |
| 394 | QUERY_WAS_CANCELLED | |

Everything else with a code (e.g. 6 CANNOT_PARSE_TEXT, 27 CANNOT_PARSE_INPUT,
53 TYPE_MISMATCH, 60 UNKNOWN_TABLE, 62 SYNTAX_ERROR, 117 INCORRECT_DATA,
164 READONLY, 497 ACCESS_DENIED) is a rejection of *this request*: either the
data or the schema. Only the data case can be bisected; a schema/permission
error affects every row and bisecting it would dead-letter everything. The
plan treats codes 60, 62, 164, 497, 81 (UNKNOWN_DATABASE) and 16 (NO_SUCH_COLUMN_IN_TABLE)
as **stall-and-alert** (retry with backoff like an outage — an operator has to
fix the schema; dropping data will not help), and every other coded error as a
row-level rejection to bisect.

Repo conventions that apply:

- Comments explain *why*, never what (CLAUDE.md "Conventions"). Every constant
  in this file carries a why-comment; keep that.
- Test names are sentences (`test_reading_does_not_raise_nogroup_after_bootstrap`).
- Tests that need Redis skip when it is unreachable (see the `client` fixture
  in `backend/tests/test_writer_bootstrap.py:17-28`). Tests of `_flush` itself
  need neither Redis nor ClickHouse: hand `_flush` a fake client object whose
  `insert` raises what you want (pattern: the `_no_db` fixture in
  `backend/tests/test_writer_row_types.py:41-46` monkeypatches `enrich_event`).
- No new dependencies.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up` | postgres/redis/clickhouse healthy |
| Writer unit tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_writer_flush_failures.py backend/tests/test_writer_row_types.py backend/tests/test_writer_bootstrap.py -q` | all pass |
| Full suite | `make test` | `N passed, 2 deselected` |
| Lint | `make lint` | `All checks passed!` and `already formatted` |
| Compose end-to-end | `make stack && docker compose exec -T web python manage.py ci_otlp_smoke` | `smoke OK: derived cost … landed` |

## Scope

**In scope** (the only files you should modify):
- `backend/otlp/management/commands/otlp_writer.py`
- `backend/otlp/queue.py` (add the dead-letter stream name constant only)
- `backend/tests/test_writer_flush_failures.py` (create)

**Out of scope** (do NOT touch, even though they look related):
- `backend/otlp/views.py` and `backend/otlp/quota.py` — the receiver; its 503/429 behaviour is correct and separately tested.
- `backend/otlp/enrich.py` — row enrichment; a row that fails to *build* is already handled in `_flush` (`skipped`), keep that as is.
- `clickhouse/migrations/` — no schema change; `fact_api_request` dedup on replay (REL-07 in the audit) is a separate concern, noted under Maintenance.
- `docker-compose.yml` — consumer naming is plan 015.
- Any metrics/Prometheus surface — plan 013 will read the counters this plan logs.

## Git workflow

- Branch: `advisor/012-writer-distinguishes-outage-from-poison`
- Commit per step; subject in the repo's conventional style, e.g. `fix(otlp): back off on a ClickHouse outage instead of dead-lettering the buffer` (see `git log --format=%s -8`: `fix(otlp): harden the ingest boundary`, `feat(tenancy): enforce isolation and add GDPR self-access`).
- **No AI attribution trailers of any kind** (CLAUDE.md "Attribution of your work").
- Do NOT push or open a PR unless the operator instructed it.

## Steps

### Step 1: Classify insert failures

In `otlp_writer.py`, add a module-level classifier next to the constants:

```python
from clickhouse_connect.driver.exceptions import ClickHouseError

# Server error codes that mean "try again later", not "this data is bad". A
# memory-limit or too-many-parts rejection clears on its own once merges catch
# up; dead-lettering on it would throw away good rows for a condition the next
# attempt does not have.
TRANSIENT_CODES = frozenset({159, 202, 209, 210, 236, 241, 252, 394})

# Errors where the *schema* or *permissions* are wrong. Bisecting would
# dead-letter every row for a condition only an operator can fix, so these
# stall the writer loudly instead, like an outage.
SCHEMA_CODES = frozenset({16, 60, 62, 81, 164, 497})


def classify_failure(exc: BaseException) -> str:
    """'outage' | 'schema' | 'rejected'.

    clickhouse-connect raises OperationalError with code=None for anything
    it could not get an answer to (refused, timeout, remote close) and a
    coded DatabaseError/OperationalError when the server answered with an
    error; the code, not the class, is what tells the two apart.
    """
    code = getattr(exc, "code", None)
    if not isinstance(exc, ClickHouseError) or code is None or code in TRANSIENT_CODES:
        return "outage"
    if code in SCHEMA_CODES:
        return "schema"
    return "rejected"
```

**Verify**: `.venv/bin/python -c "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.test');import sys;sys.path.insert(0,'backend');django.setup();from otlp.management.commands.otlp_writer import classify_failure;from clickhouse_connect.driver.exceptions import OperationalError,DatabaseError;print(classify_failure(OperationalError('x')),classify_failure(DatabaseError('x',code=241)),classify_failure(DatabaseError('x',code=60)),classify_failure(DatabaseError('x',code=53)))"` → `outage outage schema rejected`

### Step 2: Add the dead-letter stream

In `backend/otlp/queue.py`, next to the stream constants:

```python
# Rows ClickHouse refused, one entry per rejected row, kept so an operator can
# inspect and replay them. Bounded: a dead-letter stream that itself fills
# Redis is a second outage.
DEAD_LETTER_PREFIX = "otlp:dead:"
DEAD_LETTER_MAXLEN = 100_000


def dead_letter_stream(stream: str) -> str:
    return DEAD_LETTER_PREFIX + stream.removeprefix("otlp:")
```

**Verify**: `.venv/bin/python -c "import sys;sys.path.insert(0,'backend');from otlp.queue import dead_letter_stream;print(dead_letter_stream('otlp:events'))"` → `otlp:dead:events`

### Step 3: Make `_flush` report the outcome instead of raising for everything

Change `_flush` so that a rejection is bisected and dead-lettered *inside*
the method, and only an outage/schema error propagates:

- Keep the row-building loop and `skipped` accounting exactly as they are.
- Replace the single `ch.insert` with a call to a new method
  `_insert_or_dead_letter(ch, redis_client, kind, table, columns, built, raw_rows)`
  that:
  1. tries `ch.insert(table, built, column_names=columns)`; on success returns
     `(inserted=len(built), dead=0)`;
  2. on an exception whose `classify_failure` is `"outage"` or `"schema"`,
     re-raises (unchanged behaviour: the caller backs off);
  3. on `"rejected"`, bisects: if `len(built) == 1`, `XADD` one entry to
     `dead_letter_stream(stream)` with fields
     `{"kind": kind, "error": str(exc)[:2000], "row": json.dumps(raw_row, default=str)}`,
     `maxlen=DEAD_LETTER_MAXLEN, approximate=True`, and returns `(0, 1)`;
     otherwise splits `built`/`raw_rows` in half and recurses on each half,
     summing the results. Bisection is at most `O(n log n)` inserts and only
     happens on a genuine rejection, so the cost is acceptable; note this in a
     comment.
- `_flush` therefore needs `redis_client` and the stream name; change its
  signature to `_flush(self, ch, redis_client, kind: str, rows: list[dict]) -> tuple[int, int]`
  and update the two call sites in `handle`. Keep the raw `rows` list alongside
  `built` so the dead-letter entry carries the original decoded record, not the
  column list (the original is what an operator can re-publish).
- Log one `logger.error("Dead-lettered %d %s rows to %s", dead, kind, stream)`
  per flush when `dead > 0`. Never per row — a rejected batch of 50 000 rows
  must not produce 50 000 log lines.

**Verify**: `make lint` → passes (the new method must be under 100 columns and formatted).

### Step 4: Replace the attempt counter with wall-clock backoff and stop reading during an outage

In `handle`:

- Remove `MAX_INSERT_ATTEMPTS`. Replace with:

```python
# An outage is waited out, not counted: three quick attempts cannot tell a
# ClickHouse restart from a poison batch, and the exporter has already been
# told the data was accepted. The ceiling exists so a writer that has been
# unable to insert for half an hour restarts (compose restarts it) with a
# traceback an operator sees, rather than looking alive while doing nothing.
OUTAGE_BACKOFF_INITIAL_SECONDS = 1.0
OUTAGE_BACKOFF_MAX_SECONDS = 30.0
OUTAGE_GIVE_UP_SECONDS = 30 * 60
```

- Track `outage_since: float | None` and `backoff: float`. On an outage/schema
  failure from `_flush`: set `outage_since` if unset; if
  `time.monotonic() - outage_since > OUTAGE_GIVE_UP_SECONDS`, raise a
  `CommandError("ClickHouse unavailable for 30 minutes; exiting so the batch is reclaimed by a restart")`
  (entries stay unacked; `_reclaim` picks them up); otherwise
  `time.sleep(backoff)`, `backoff = min(backoff * 2, OUTAGE_BACKOFF_MAX_SECONDS)`,
  and **`continue` without calling `xreadgroup`**: restructure so the read
  happens only when `outage_since is None`. The simplest shape is a guard at
  the top of the loop body:

```python
            if outage_since is not None:
                # Do not take on more entries while the ones in hand cannot land.
                ...retry the flush, then sleep/backoff, then `continue`...
```

- On a successful flush reset `outage_since = None` and
  `backoff = OUTAGE_BACKOFF_INITIAL_SECONDS`, then ack exactly as today.
- Keep `_reclaim` running on its own schedule even during an outage? No —
  reclaimed entries would also just pile into the buffer. Skip reclaim while
  `outage_since is not None` and say why in a comment.
- The shutdown flush (`if buffer:` after the loop): wrap in a bounded retry —
  up to `SHUTDOWN_FLUSH_ATTEMPTS = 3` attempts with 2 s sleeps; if it still
  fails, log `logger.error("Exiting with %d rows unacked; they will be reclaimed", len(buffer))`
  and return normally. Unacked is safe; a traceback on every deploy is not.

**Verify**: `make lint` → passes; `grep -n "MAX_INSERT_ATTEMPTS" backend/otlp/management/commands/otlp_writer.py` → no output.

### Step 5: Tests

Create `backend/tests/test_writer_flush_failures.py`. Module docstring in the
repo's voice: why the writer must tell an outage from a rejection. Use the same
`_no_db` monkeypatch pattern as `test_writer_row_types.py` so `enrich_event`
is stubbed. A fake ClickHouse client:

```python
class FakeClickHouse:
    def __init__(self, fail_with=None, reject_rows=()):
        self.inserts: list[list[list]] = []
        self.fail_with = fail_with          # raise this on every insert
        self.reject_rows = set(reject_rows) # raise DatabaseError(code=53) when any of these session ids is in the batch
    def insert(self, table, rows, column_names):
        ...
```

and a fake Redis recording `xadd`/`xack` calls (`redis.Redis` is not needed for
`_flush`; for `handle` use the real Redis via the bootstrap fixture pattern, or
test the loop's helper functions directly if you extract them — prefer
extracting a `_handle_flush_failure(...)` helper so it is unit-testable).

Cases (sentence names):

1. `test_a_transport_failure_is_an_outage_not_a_dead_letter` — `fail_with=OperationalError("refused")`: `_flush` raises, `xadd` never called.
2. `test_a_memory_limit_rejection_is_treated_as_transient` — `DatabaseError("...", code=241)` → raises, no dead letter.
3. `test_a_schema_error_stalls_rather_than_dropping` — code 60 → raises.
4. `test_a_bad_row_is_bisected_out_and_the_rest_land` — 8 rows, one marked to reject with code 53: exactly one `xadd` to `otlp:dead:events` whose `row` field decodes to the bad row, `inserts` contain the other 7 (across bisection calls), return value `(7, 1)`.
5. `test_dead_letter_entries_carry_the_error_and_are_bounded` — the `xadd` call used `maxlen=DEAD_LETTER_MAXLEN` and `approximate=True`, and `error` is present.
6. `test_backoff_doubles_and_caps` — drive the extracted failure handler with a fake clock (`monkeypatch.setattr(time, "sleep", record)` and `time.monotonic`) through five outage failures: sleeps are `1, 2, 4, 8, 16` then `30, 30`.
7. `test_the_writer_gives_up_after_the_ceiling_with_entries_unacked` — advance the fake clock past `OUTAGE_GIVE_UP_SECONDS`: `CommandError` raised, `xack` never called.
8. `test_no_new_entries_are_read_while_an_outage_is_open` — if you kept the loop inline, run one iteration with a fake Redis whose `xreadgroup` asserts it is not called while `outage_since` is set.
9. `test_shutdown_flush_retries_then_leaves_entries_unacked` — three failures on the shutdown path: no traceback (returns), `xack` not called, error logged (use `caplog`).

**Verify**: `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_writer_flush_failures.py -q` → `9 passed`

### Step 6: Whole-suite and end-to-end gates

**Verify**: `make lint` → clean; `make test` → all pass, 2 deselected; `make stack` then `docker compose exec -T web python manage.py ci_otlp_smoke` → `smoke OK`. Then a manual outage drill: `docker compose stop clickhouse`, post one export (re-run the smoke command — it will time out waiting; that is expected), watch `docker compose logs -f otlp-writer` show backoff lines and no "Dead-lettering", `docker compose start clickhouse`, and confirm the smoke's tenant fact eventually lands (`docker compose exec -T web python manage.py ci_otlp_smoke` again → OK).

## Test plan

- New: `backend/tests/test_writer_flush_failures.py`, nine cases listed in Step 5, modelled on `backend/tests/test_writer_row_types.py` (fake enrichment, no services) and `backend/tests/test_writer_bootstrap.py` (real Redis with skip).
- Existing tests that must keep passing unchanged: `test_writer_row_types.py`, `test_writer_bootstrap.py`, `test_writer_enrichment.py`, `backend/tests/agent_e2e/` (`-m agent_container`, Docker required; they call `Command._event_row` directly, which this plan does not change).
- Verification: the commands in Step 5 and Step 6.

## Done criteria

Machine-checkable. ALL must hold:

- [ ] `make lint` exits 0
- [ ] `make test` exits 0; `backend/tests/test_writer_flush_failures.py` exists with ≥ 9 passing tests
- [ ] `grep -n "MAX_INSERT_ATTEMPTS" backend/otlp/management/commands/otlp_writer.py` returns nothing
- [ ] `grep -n "OUTAGE_GIVE_UP_SECONDS\|classify_failure\|dead_letter_stream" backend/otlp/management/commands/otlp_writer.py` returns ≥ 3 lines
- [ ] `docker compose exec -T web python manage.py ci_otlp_smoke` prints `smoke OK`
- [ ] No files outside the in-scope list are modified (`git status`)
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back (do not improvise) if:

- The code at the locations in "Current state" doesn't match the excerpts.
- `clickhouse_connect` in the venv is not 1.7.x, or its `Error` class has no `code` attribute (`.venv/bin/python -c "from clickhouse_connect.driver.exceptions import Error; print(Error('x', code=1).code)"` must print `1`) — the classifier depends on it.
- A ClickHouse insert of a batch containing one malformed row succeeds partially in your manual test (ClickHouse inserts are atomic per block; if you observe otherwise, the bisection assumption is wrong).
- Implementing "stop reading during an outage" requires changing `_reclaim`'s signature or the consumer-group semantics in `queue.py` beyond adding constants.
- A step's verification fails twice after a reasonable fix attempt.

## Maintenance notes

- Plan 013 (metrics) should export `writer_rows_dead_lettered_total` and
  `writer_outage_seconds` from the counters this plan logs; the log lines
  are the interim signal.
- Replay of `otlp:dead:<stream>` is deliberately not built here: an operator
  can `XRANGE` the stream, fix the cause, and `XADD` the `row` field back onto
  `otlp:<stream>` as a one-element batch. Document that in `docs/operations.md`
  when plan 013/014 create that file.
- REL-07 from the audit: a crash between insert and ack still replays a
  batch, and `fact_api_request` is a plain `MergeTree`, so direct readers
  (`analytics/sessions.py`, `reconcile_smoke`) can double count. Deferred; the
  rollup path dedups on `event_uid`. Reviewer: confirm this plan did not change
  ack ordering (insert → ack) — that ordering is the reason duplicates rather
  than losses are the failure mode.
- Reviewer should scrutinise: that `xreadgroup` is genuinely not called while
  `outage_since` is set (test 8), and that the schema-code set does not include
  a code that a bad *row* can produce (117 INCORRECT_DATA and 53 TYPE_MISMATCH
  must stay in the "rejected" class).
