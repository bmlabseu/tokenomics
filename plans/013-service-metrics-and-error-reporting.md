# Plan 013: Tokenomics exposes Prometheus metrics for its own ingest pipeline, correlates logs by request id, and can report errors to Sentry

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/common backend/otlp backend/config/settings/base.py backend/config/urls.py backend/config/celery.py pyproject.toml docker-compose.yml docs/operations.md`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: LOW
- **Depends on**: none (plan 012 adds the dead-letter counter this plan exports; if 012 has not landed, export the counter with the log-line names that exist and leave a TODO-free note in the maintenance section)
- **Category**: dx (observability)
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

There is no metrics, alerting, tracing or error-reporting surface for the
service at all. The two failure modes that cost a paying tenant money — the
writer dropping batches and the Redis queue backing up — produce only log
lines. `ingest_stats:*` counters are written to Redis by the receiver and read
by nothing. Queue depth is only ever read inline as an admission check.
`CELERY_RESULT_BACKEND = None`, so a beat task raising (the nightly
`reconcile_smoke` included) is observed by nobody. Logs carry no request id,
so "tenant X says their 14:00 exports are missing" cannot be traced from a
receiver `503` to a queue entry to a writer flush.

After this plan: `GET /metrics` on the web process and on each writer serves
Prometheus text; every request carries an `X-Request-ID` that appears in every
log line it produces and travels with the queue entry to the writer; setting
`SENTRY_DSN` turns ERROR-level records and unhandled exceptions into Sentry
events; `docs/operations.md` lists the alert rules an operator should set.

## Current state

Files:

- `backend/otlp/quota.py:100-137` — `observe()` schedules `_observe()`, which writes per-tenant hourly counters to Redis and nothing reads them:

```python
async def _observe(
    tenant_id: int, signal: str, *, accepted: int, rejected: int, seconds: float
) -> None:
    try:
        redis = client()
        bucket = time.strftime("%Y%m%d%H", time.gmtime())
        pipe = redis.pipeline(transaction=False)
        key = f"ingest_stats:{tenant_id}:{bucket}"
        pipe.hincrby(key, f"{signal}_accepted", accepted)
        pipe.hincrby(key, f"{signal}_rejected", rejected)
        pipe.hincrby(key, f"{signal}_exports", 1)
        pipe.expire(key, 172800)
        await pipe.execute()
    except Exception:  # noqa: S110
        pass
```

- `backend/otlp/queue.py:57-70` — `publish()` reads `XLEN` inline and raises `QueueFull` above `MAX_STREAM_DEPTH`; nothing exports the depth.
- `backend/otlp/management/commands/otlp_writer.py` — logs `Reclaimed %d pending entries` (`:292`), `Skipped %d malformed %s rows` (`:316`), `Dead-lettering …` (`:237`), `ClickHouse insert failed` (`:321`); no counters. It is a management command with no HTTP server.
- `backend/common/logging.py:58-84` — `JsonFormatter` emits one JSON object per line and copies any `extra=` fields; there is no request id or tenant id unless a caller passes one:

```python
class JsonFormatter(logging.Formatter):
    """One JSON object per line, with tenant context when available."""
    ...
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        # Anything passed via `extra=` lands here. `tenant_id` in particular is
        # what makes a production incident tractable.
        for key, value in record.__dict__.items():
            if key not in self.RESERVED and not key.startswith("_"):
                payload[key] = value
```

- `backend/common/health.py` — `live` and `ready` (`/api/v1/health`, `/api/v1/health/ready` in `backend/config/urls.py:32-33`); `ready` checks Postgres, Redis (via the cache) and ClickHouse (`guard._clickhouse().query("SELECT 1")`).
- `backend/config/settings/base.py:112-126` — `MIDDLEWARE` (SecurityMiddleware, WhiteNoise, Session, Common, Csrf, Auth, allauth, Messages, XFrameOptions, `accounts.middleware.TenantMiddleware`); `:338-364` — `LOGGING` with the `scrub_pii` filter, `json` formatter, console handler, root level from `LOG_LEVEL`, `otlp.views` pinned to WARNING; `:265-273` — Celery: `CELERY_RESULT_BACKEND = None`, `acks_late`, time limits.
- `backend/config/celery.py` — the beat schedule (a dict on `app.conf.beat_schedule`), `test_celery_wiring.py` asserts every entry names a registered task.
- `docker-compose.yml:110-171` — `web` (uvicorn `--workers ${WEB_WORKERS:-4}`, port 8000), `otlp-writer`, `otlp-writer-metrics` (no ports).
- `pyproject.toml:17-53` — runtime dependencies; every one has a why-comment. CLAUDE.md: "Do not add a dependency without a reason you would defend in review."

Repo conventions: why-comments; sentence test names; settings read via `env(...)` from `django-environ`; the receiver's logger is deliberately at WARNING because per-request logging would drown everything (`base.py:360-363`) — keep that, sample instead.

## Commands you will need

| Purpose | Command | Expected |
|---|---|---|
| Install after editing pyproject | `.venv/bin/pip install -e ".[dev]"` | exit 0 |
| Targeted tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_metrics_endpoint.py backend/tests/test_request_ids.py backend/tests/test_celery_wiring.py -q` | pass |
| Full suite / lint | `make test`, `make lint` | pass / clean |
| Stack | `make stack` then `curl -s localhost:8000/metrics \| head` | Prometheus text |
| Compose e2e | `docker compose exec -T web python manage.py ci_otlp_smoke` | `smoke OK` |

## Scope

**In scope**:
- `pyproject.toml` (add `prometheus-client`; add `sentry-sdk[django,celery]` as an *optional* extra `[project.optional-dependencies] sentry`)
- New `backend/common/metrics.py`, `backend/common/request_id.py`
- `backend/common/logging.py` (read the contextvar), `backend/common/health.py` (no change unless needed)
- `backend/otlp/views.py` (increment counters, one sampled INFO line), `backend/otlp/queue.py` (carry request id in the entry; depth gauge), `backend/otlp/quota.py` (unchanged behaviour; counters added), `backend/otlp/management/commands/otlp_writer.py` (counters + tiny HTTP metrics server)
- `backend/config/settings/base.py` (middleware, `SENTRY_DSN`, `METRICS_PORT`), `backend/config/urls.py` (`/metrics`), `backend/config/celery.py` (signal hooks for task failure counter)
- `docker-compose.yml` (writer metrics ports on `127.0.0.1`, `PROMETHEUS_MULTIPROC_DIR`)
- New `docs/operations.md` ("Metrics and alerts" section; plan 014 adds "Backup and restore" to the same file — create it if absent, append if present)
- Tests: new `backend/tests/test_metrics_endpoint.py`, `backend/tests/test_request_ids.py`

**Out of scope**:
- Any dashboard JSON, Grafana provisioning, or an alerting system — this plan exposes the signals and documents rules.
- Changing what the receiver returns (503/429 semantics) or the writer's retry logic (plan 012).
- OpenTelemetry self-instrumentation/tracing of Tokenomics — deliberately not chosen: the product terminates OTLP itself and a second OTel SDK in-process invites confusion; Prometheus pull is the smaller dependency.
- The `ingest_stats` Redis hashes: leave them; a future billing meter (audit DIR-05) may read them. Do not remove.

## Git workflow

- Branch: `advisor/013-service-metrics-and-error-reporting`
- Commits per step; subjects like `feat(ops): expose Prometheus metrics for the receiver and writer`.
- No AI attribution trailers. No push/PR unless instructed.

## Steps

### Step 1: Dependencies, with reasons

In `pyproject.toml` `[project] dependencies`, add:

```toml
    # Operators alert on queue depth and writer lag; without a scrape surface
    # the only signal is a log line nobody is tailing. Pull-based and
    # dependency-free, which is why it is this and not an OTel SDK.
    "prometheus-client>=0.21",
```

and a new optional extra:

```toml
sentry = [
    # Optional: set SENTRY_DSN to ship ERROR records and unhandled exceptions.
    # Not a hard dependency because self-hosters may not want a third-party
    # error sink, and the metrics above carry the failure counts either way.
    "sentry-sdk[django,celery]>=2.20",
]
```

Run `.venv/bin/pip install -e ".[dev,sentry]"`.

**Verify**: `.venv/bin/python -c "import prometheus_client, sentry_sdk; print('ok')"` → `ok`

### Step 2: Request ids in every log line

Create `backend/common/request_id.py`:

- a `contextvars.ContextVar[str] request_id` and `tenant_id`;
- `RequestIdMiddleware` (ASGI- and WSGI-compatible Django middleware): read
  `X-Request-ID` if present and ≤ 128 chars of `[A-Za-z0-9._-]`, else mint
  `uuid4().hex`; set the contextvar; set the response header `X-Request-ID`.
  Why-comment: the proxy in front (nginx) may already mint one; accepting it
  lets a customer quote the id they saw.
- Insert it **first** in `MIDDLEWARE` (before `SecurityMiddleware`) so even a
  rejected request is correlatable.

In `common/logging.py` `JsonFormatter.format`, add `payload["request_id"]`
and `payload["tenant_id"]` from the contextvars when set (do not overwrite an
explicit `extra=tenant_id`). In `otlp/views.py`, after the key resolves, set
the `tenant_id` contextvar; in `otlp/queue.py:publish`, add the current
request id to the stream entry (`{"batch": ..., "rid": rid}`), and in the
writer, when decoding an entry, log skipped/dead-lettered rows with
`extra={"request_id": rid}` (read `fields.get(b"rid")`). Keep the entry shape
backward compatible: entries without `rid` still decode.

Tests, `backend/tests/test_request_ids.py`:
- `test_a_response_echoes_the_request_id_it_was_given` (Django test client, `HTTP_X_REQUEST_ID="abc-123"` on `/api/v1/health`).
- `test_a_request_without_an_id_is_minted_one` (header present, 32 hex chars).
- `test_an_oversized_or_unsafe_id_is_replaced` (300-char header → different, safe value).
- `test_log_records_inside_a_request_carry_the_id` — use `caplog` with the `JsonFormatter` attached to a handler; call a view that logs at WARNING; parse the JSON line; assert `request_id`.

**Verify**: `.venv/bin/pytest backend/tests/test_request_ids.py -q` (with env) → `4 passed`

### Step 3: Metrics registry and the `/metrics` endpoint on `web`

Create `backend/common/metrics.py` defining, with `prometheus_client`:

| name | type | labels | source |
|---|---|---|---|
| `tokenomics_otlp_exports_total` | Counter | `signal`, `outcome` (`accepted`/`rejected`/`unauthorized`/`shed`/`over_quota`) | `otlp/views.py` response paths |
| `tokenomics_otlp_records_total` | Counter | `signal`, `outcome` (`accepted`/`rejected`/`ignored`/`redacted`) | from the `DecodedBatch` counts |
| `tokenomics_otlp_request_seconds` | Histogram | `signal` | receiver wall time (the `seconds` already passed to `quota.observe`) |
| `tokenomics_queue_depth` | Gauge | `stream` | set from the `XLEN` already read in `publish` (cheap: one gauge set per export) |
| `tokenomics_writer_rows_total` | Counter | `stream`, `outcome` (`inserted`/`skipped`/`dead_lettered`) | writer |
| `tokenomics_writer_insert_seconds` | Histogram | `stream` | writer, around `ch.insert` |
| `tokenomics_writer_pending_entries` | Gauge | `stream` | writer, `XPENDING` summary count sampled every `CLAIM_INTERVAL_SECONDS` |
| `tokenomics_writer_reclaimed_total` | Counter | `stream` | writer `_reclaim` |
| `tokenomics_celery_task_failures_total` | Counter | `task` | `task_failure` signal in `config/celery.py` |

Multiprocess: uvicorn runs `--workers 4`. Use `prometheus_client.multiprocess`:
set `PROMETHEUS_MULTIPROC_DIR` (default `/tmp/tokenomics-prom` created at startup —
a `tempfile.mkdtemp` fallback when unset), build the registry with
`MultiProcessCollector` in the `/metrics` view, and document that the directory
must be per-container (it is; each compose service is its own container). Add
`METRICS_ENABLED = env.bool("METRICS_ENABLED", default=True)` to settings.

Endpoint: `backend/common/metrics.py:metrics_view` (plain Django view, `never_cache`),
mounted at `path("metrics", ...)` in `backend/config/urls.py` next to the health
routes — **not** under `/api/v1/`, so nginx's `/api/` proxy does not expose it
publicly by default (check `web/nginx.conf`: `/metrics` is not proxied; that is
the intended posture — scrape the container port, not the public origin).
Note in the view docstring that it is unauthenticated by design and must stay
off the public ingress.

Wire the receiver: in `otlp/views.py` increment the counters at each return
path (find them by the status codes: 401, 429, 503, 200, 415/400) and observe
the histogram; add one **sampled** INFO line per export (`if random.random() < settings.OTLP_LOG_SAMPLE_RATE`, default `0.01`) with `extra={"tenant_id": ..., "signal": ..., "accepted": ..., "rejected": ...}` — the logger stays at WARNING by default, so also set the sampled line's logger to `otlp.ingest` (a new name not pinned to WARNING).

Tests, `backend/tests/test_metrics_endpoint.py`:
- `test_metrics_endpoint_serves_prometheus_text` — GET `/metrics` → 200, body contains `# TYPE tokenomics_otlp_exports_total counter`.
- `test_an_export_increments_the_export_counter` — post a valid protobuf export like `backend/tests/test_otlp_traces_metering.py` does (monkeypatch `queue.publish`), then GET `/metrics` and assert the `accepted` sample increased by 1.
- `test_metrics_can_be_disabled` — `override_settings(METRICS_ENABLED=False)` → 404.

**Verify**: `.venv/bin/pytest backend/tests/test_metrics_endpoint.py -q` → `3 passed`; `make stack && curl -s localhost:8000/metrics | grep -c '^tokenomics_'` → ≥ 5.

### Step 4: Writer metrics server

The writer is a management command with no HTTP server. Choice: **each writer
serves its own `/metrics`** via `prometheus_client.start_http_server(port)`
in a daemon thread at the start of `handle`, port from
`settings.WRITER_METRICS_PORT` (default 9101; `0` disables). Justification
(put it in a comment): pushing through Redis would make Redis a dependency of
observability during exactly the outage where Redis is the thing under
pressure, and a pushgateway is one more process; a per-container scrape port
is what compose/k8s scrape naturally.

Increment the counters in `_flush` (rows inserted/skipped, insert latency),
`_reclaim` (reclaimed), and the dead-letter path (if plan 012 has landed,
`outcome="dead_lettered"`; otherwise wrap the existing "Dead-lettering" branch).
Sample `XPENDING` once per reclaim interval into the gauge.

`docker-compose.yml`: add `ports: ["127.0.0.1:9101:9101"]` to `otlp-writer` and
`["127.0.0.1:9102:9101"]` to `otlp-writer-metrics` with a comment that these
are scrape ports bound to loopback.

Test: `test_writer_exposes_its_metrics_port` — call the helper that starts the
server on port 0 (make the helper return the bound port), `urllib.request.urlopen`
it, assert `tokenomics_writer_rows_total` in the body. Keep it in
`test_metrics_endpoint.py`.

**Verify**: `make stack`; `curl -s 127.0.0.1:9101/metrics | grep tokenomics_writer` → lines present.

### Step 5: Celery failures and optional Sentry

In `backend/config/celery.py`, connect `celery.signals.task_failure` to
increment `tokenomics_celery_task_failures_total{task=sender.name}` and log at ERROR
with `extra={"task": ..., "task_id": ...}` (today a failing beat task is a
warning in the worker log only). Keep `test_celery_wiring.py` passing.

Sentry: in `backend/config/settings/base.py`, after LOGGING:

```python
SENTRY_DSN = env("SENTRY_DSN", default="")
if SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[DjangoIntegration(), CeleryIntegration(),
                      LoggingIntegration(level=None, event_level=logging.ERROR)],
        send_default_pii=False,   # invariant 9: no prompt/code content, and no emails
        traces_sample_rate=0.0,
        environment=env("SENTRY_ENVIRONMENT", default="self-hosted"),
        before_send=common.logging.scrub_event,   # reuse the PII scrubber on message/exception strings
    )
```

Add `scrub_event(event, hint)` to `common/logging.py` that runs `scrub()` over
`event["message"]`, `logentry.message` and exception `value`s. Import guarded so
a build without the `sentry` extra and without `SENTRY_DSN` never imports
`sentry_sdk`. Test: `test_sentry_events_are_scrubbed` — call `scrub_event`
with an event containing an email and a `Bearer` token → both replaced.

**Verify**: `make lint`; `.venv/bin/pytest backend/tests/test_celery_wiring.py backend/tests/test_metrics_endpoint.py backend/tests/test_request_ids.py -q` → pass.

### Step 6: `docs/operations.md`

Create (or append to) `docs/operations.md` with a "Metrics and alerts"
section: where `/metrics` is served (web `:8000/metrics`, writers `:9101`),
that it must not be on the public ingress, the metric families from Step 3,
the request-id header, `SENTRY_DSN`, and the alert rules to set with suggested
thresholds:

| Alert | Expression sketch | Why |
|---|---|---|
| Writer stalled | `increase(tokenomics_writer_rows_total{outcome="inserted"}[10m]) == 0 and tokenomics_queue_depth > 0` | exports accepted but nothing lands |
| Dead letters | `increase(tokenomics_writer_rows_total{outcome="dead_lettered"}[1h]) > 0` | rows ClickHouse refused; inspect `otlp:dead:*` |
| Queue backing up | `tokenomics_queue_depth > 0.5 * OTLP_QUEUE_MAX_DEPTH` | shed imminent |
| Shedding | `rate(tokenomics_otlp_exports_total{outcome=~"shed\|over_quota"}[5m]) > 0` | laptops are buffering |
| Beat task failing | `increase(tokenomics_celery_task_failures_total[1d]) > 0` | reconcile/rollup/mirror broke |
| Readiness | `/api/v1/health/ready` non-200 | dependency down |

Match the tone of `docs/adding-an-agent.md` (why before what).

**Verify**: `test -f docs/operations.md && grep -c "tokenomics_" docs/operations.md` → ≥ 6.

### Step 7: Gates

**Verify**: `make lint` → clean; `make test` → pass; `docker compose exec -T web python manage.py ci_otlp_smoke` → `smoke OK`; `curl -s localhost:8000/metrics | grep 'tokenomics_otlp_exports_total{.*accepted' ` → a sample ≥ 1 after the smoke.

## Test plan

- `backend/tests/test_request_ids.py` (4 tests), `backend/tests/test_metrics_endpoint.py` (5 tests incl. writer port and Sentry scrub), `test_celery_wiring.py` unchanged.
- Pattern files: `backend/tests/test_otlp_traces_metering.py` (posting a real export with `queue.publish` patched), `backend/tests/test_hook_endpoint_contract.py` (URL resolution assertions — add one that `/metrics` resolves to the metrics view and is **not** under `/api/v1/`).

## Done criteria

- [ ] `make lint` and `make test` exit 0; ≥ 9 new tests pass
- [ ] `curl -s localhost:8000/metrics` returns ≥ 5 `tokenomics_` families on the running stack; `curl -s 127.0.0.1:9101/metrics` returns writer families
- [ ] A request to `/api/v1/health` returns an `X-Request-ID` header
- [ ] `docs/operations.md` exists with the alert table
- [ ] `.venv/bin/python -c "import django,os;os.environ['DJANGO_SETTINGS_MODULE']='config.settings.test';import sys;sys.path.insert(0,'backend');django.setup();import sys;print('sentry_sdk' in sys.modules)"` → `False` (not imported without a DSN)
- [ ] Only in-scope files modified; `plans/README.md` updated

## STOP conditions

- Excerpts in "Current state" do not match.
- `prometheus_client` multiprocess mode cannot write to the chosen directory inside the image (the runtime user is `app`, uid 10001 — see `Dockerfile`); report rather than switching to single-process mode silently.
- Adding a first middleware breaks `test_tenant_isolation.py` or the CSRF tests (`X-Request-ID` must not touch auth).
- `sentry_sdk` import at settings load slows startup measurably or fails in the test settings.

## Maintenance notes

- Plan 012's dead-letter path and outage backoff should each increment/set a
  metric here (`dead_lettered`, and a new `tokenomics_writer_outage_seconds` gauge).
- Plan 014's backup job should expose `tokenomics_backup_last_success_timestamp`.
- Any new response path in `otlp/views.py` must increment
  `tokenomics_otlp_exports_total` with an `outcome`; a reviewer should grep return
  statements against the counter labels.
- The audit's DIR-05 (billing meter) may later read `ingest_stats`; this plan
  deliberately leaves those hashes untouched.
