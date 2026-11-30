# Operations

Connecting GitHub, GitLab or Bitbucket — the App/application setup, required
permissions and webhook events, and the environment variables this all reads
— is its own page: [`code-hosts.md`](code-hosts.md). Hardening the ClickHouse
container itself — a least-privilege read user, encryption at rest, what
replication would change — is its own page too:
[`clickhouse-production.md`](clickhouse-production.md).

## Backup and restore

A backup briefly stops the ClickHouse writers and the Celery worker/beat
while it snapshots and writes the manifest. Ingestion does not stop: the
receiver keeps answering 200 and the Redis streams buffer until the writers
restart, which is the same property that carries the pipeline through any
other downstream stall.

Postgres holds the control plane (tenants, ingest keys, developer identities,
closed periods). ClickHouse holds the fact store (400 days of billing-grade
facts, 1095 days of rollups). Both run as a single container on a named
volume with no replica. Losing the disk loses every tenant's spend history
and the control plane, so this is not optional infrastructure.

### What is backed up, and what is not

| Store | Backed up | How |
|---|---|---|
| Postgres | Yes | `pg_dump -Fc` (custom format: compressed, and `pg_restore` can select objects or restore in parallel from it, which a plain `.sql` dump cannot) |
| ClickHouse | Yes | Native `BACKUP DATABASE tokenomics`, which is why it must be database-level rather than a per-table `SELECT ... FORMAT Native`: it carries the materialised views *and* the fact tables they populate as one unit. Since [`0019_facts_are_not_claude_only.sql`](../clickhouse/migrations/0019_facts_are_not_claude_only.sql) stopped materialised views from backfilling, a restored `event_raw`/`metric_raw` does not regenerate `fact_api_request` or the rollups on its own — they have to be *in* the backup |
| Redis | **No** | The AOF is the in-flight buffer between the OTLP receiver and the ClickHouse writer, not a record of anything durable. Under normal operation the writer drains it within seconds; backing it up would capture at most a few seconds of telemetry that has either already landed in ClickHouse or is about to. If Redis is lost, the worst case is losing whatever a laptop exported in the last few seconds before the writer next runs — not a gap in history |

### Where backups land

`scripts/backup.sh` (invoked as `make backup`) writes one **stamped, paired**
backup per run to the `backups` named volume, mounted at `/backups` on both
the `postgres` and `clickhouse` containers:

```
/backups/<UTC timestamp>/postgres.dump      # pg_dump, this stamp
/backups/<UTC timestamp>/MANIFEST           # table/row counts at backup time
/backups/clickhouse/<UTC timestamp>/        # ClickHouse's own native backup
```

One stamp for both stores is load-bearing: a restore drill (and a real
restore) is only meaningful if the Postgres dump and the ClickHouse backup
were taken at the same moment. `scripts/backup.sh` produces exactly one pair
per invocation; it is the path CI and the drill verify.

The `MANIFEST` records the Postgres table count and, for
`event_raw`, `metric_raw`, `fact_api_request` and `session_interval`, the row
count ClickHouse's own `system.parts` reported at backup time. It exists so a
restore can be checked against something more specific than "the command
exited zero" — a backup or restore that silently dropped a table looks
identical to a clean one otherwise.

Setting `BACKUP_S3_URL` (plus `BACKUP_S3_ACCESS_KEY`/`BACKUP_S3_SECRET_KEY`)
points the ClickHouse leg at `BACKUP ... TO S3(...)` instead of the local
disk. There is no equivalent for the Postgres leg or for shipping the whole
`backups` volume off-box; for that, `rclone sync` or `aws s3 sync` the volume
on whatever schedule fits, from the host or from a sidecar with the volume
mounted. None of the scripts here ever print `BACKUP_S3_SECRET_KEY` or a
ClickHouse/Postgres password — if you add a step that does, that is a bug.

### Running it

On demand:

```
make backup            # writes one stamped backup, prunes anything past BACKUP_KEEP
make restore-drill      # restores the newest backup into scratch databases and verifies it
```

Scheduled, without external cron: `docker compose --profile ops up -d` starts
`backup-postgres` and `backup-clickhouse`, two containers that each loop their
own backup step once every 24 hours (`sleep 86400`) using the vendor image
that has the tool they need (`pg_dump` lives in the `postgres` image,
`clickhouse-client` in the ClickHouse one — no single lightweight image has
both, and giving a backup container the Docker socket just to shell out to
`docker compose exec` is a bigger attack surface than two containers with
narrow jobs).

These two loops mirror `scripts/backup.sh`'s Postgres and ClickHouse steps,
but they are **not** the path the restore drill or CI exercises, and they run
on their own independent clocks rather than a shared trigger — so the
Postgres dump one of them writes on a given day and the ClickHouse backup the
other writes that same day are not guaranteed to share a stamp the way
`make backup`'s pair always does. Treat them as a convenience for unattended
scheduling in an environment with no host cron, not as a drop-in replacement
for `make backup` in a pipeline that needs a paired, verifiable backup. The
supported production pattern is a host cron entry (or systemd timer, or an
orchestrator's scheduled job) running `make backup` directly:

```
0 3 * * * cd /opt/tokenomics && make backup >> /var/log/tokenomics-backup.log 2>&1
```

### Restoring

**The drill** (safe to run any time; touches nothing live):

```
make restore-drill
```

This restores the newest backup's Postgres dump into a scratch database
(`tokenomics_restore_<stamp>`) and its ClickHouse backup into a scratch database of
the same name via `RESTORE DATABASE tokenomics AS tokenomics_restore_<stamp> FROM
Disk(...)`, runs `backup_verify` (inside the `web` container, which has a
read-only mount of `/backups` for exactly this) to compare both against the
MANIFEST, and drops both scratch databases whether or not verification
passed. Run it in CI on every push to `main`'s `compose` job, so a change
that breaks `BACKUP`/`RESTORE` — a ClickHouse upgrade, a config change to
`deploy/clickhouse/backups.xml`, a Postgres role change — fails there instead
of during an actual incident.

**A real restore** (stops the writers, replaces the live databases):

```
make restore STAMP=<timestamp> RESTORE_I_UNDERSTAND=1
```

`scripts/restore.sh` refuses to run against the live databases without
`RESTORE_I_UNDERSTAND=1` — there is no untyped way to overwrite `tokenomics` by
accident. When it does run:

1. `web`, both `otlp-writer*` services, `worker` and `beat` are stopped.
   A writer still inserting into a database mid-`DROP` is exactly the kind
   of corruption a restore exists to fix, not cause.
2. Postgres is restored with `pg_restore --clean --if-exists`, which drops
   and recreates each object before restoring it — so the target database
   ends up looking exactly like the backup, not like the backup layered on
   top of whatever was already there.
3. ClickHouse's `tokenomics` database is dropped and restored with `RESTORE
   DATABASE tokenomics FROM Disk(...) SETTINGS allow_non_empty_tables=false` —
   the setting is there so a restore into a database that unexpectedly still
   has data in it fails loudly rather than merging.
4. The `migrate` job runs. The backup may predate a schema change that has
   since shipped; skipping this would restore old rows into an old schema
   and leave the system unable to serve current code.
5. `web`, the writers, `worker` and `beat` are started again.

### RPO

A nightly `make backup` means a disaster loses at most the day's not-yet-backed-up
facts and control-plane changes — roughly 24 hours in the worst case, less in
the common one. The Redis buffer on top of that holds at most whatever
laptops exported since the writer's last flush, normally seconds.

### Retention and old data

Retention TTLs mean a backup older than 90 days can contain raw event rows
the live system has already dropped (`event_raw`/`metric_raw` carry a 90-day
TTL; `fact_api_request` carries 400 days; the rollups carry 1095). Restoring
an old backup resurrects those rows until the next TTL merge runs. If a
customer asks what a restore implies for a stated retention guarantee, this
is the caveat: retention describes what the live system serves, not what a
disaster-recovery backup can never contain.

## Metrics and alerts

There was no metrics, alerting, tracing or error-reporting surface for the
service at all until this. The two failure modes that cost a paying tenant
money -- the writer dropping batches, and the Redis queue backing up -- used
to produce only log lines, and `ingest_stats:*` (still written, still worth
knowing about -- see below) is written to Redis by the receiver and read by
nothing. This section is what an operator scrapes and alerts on instead.

### Where it is served

| Process | Endpoint | Notes |
|---|---|---|
| `web` | `:8000/metrics` | Multiprocess-aware: uvicorn runs `--workers N`, so this merges each worker's counters via `prometheus_client.multiprocess.MultiProcessCollector` reading `PROMETHEUS_MULTIPROC_DIR` (`/tmp/tokenomics-prom` in the shipped compose file). `METRICS_ENABLED=false` turns the endpoint into a 404 rather than an empty scrape. |
| `otlp-writer` (events) | `127.0.0.1:9101/metrics` | One process, no multiprocess merge needed. `WRITER_METRICS_PORT=0` disables it. |
| `otlp-writer-metrics` (metrics stream) | `127.0.0.1:9102/metrics` on the host, `9101` in the container | Same binary, same default port -- the two writers only collide on the *host* side, which is why the compose file maps them to different published ports. |

`/metrics` is deliberately mounted at the root, not under `/api/v1/` --
`web/nginx.conf` does not proxy `/metrics`, so it never reaches the public
origin through the SPA's nginx. It carries no authentication of its own
(a Prometheus scraper has neither a session cookie nor a tenant's ingest
key), which is exactly why it must never be exposed beyond the container
network: point Prometheus at the container port directly, never at a
public load balancer.

### Metric families

| Name | Type | Labels | What it means |
|---|---|---|---|
| `tokenomics_otlp_exports_total` | Counter | `signal`, `outcome` (`accepted`/`rejected`/`unauthorized`/`shed`/`over_quota`) | One export request, one increment, at every return path the receiver has. |
| `tokenomics_otlp_records_total` | Counter | `signal`, `outcome` (`accepted`/`rejected`/`ignored`/`redacted`) | Individual log events / metric points / spans inside accepted exports. |
| `tokenomics_otlp_request_seconds` | Histogram | `signal` | Receiver wall time per export. |
| `tokenomics_queue_depth` | Gauge | `stream` | `XLEN` of the Redis stream, sampled on every publish. Compare against `OTLP_QUEUE_MAX_DEPTH`. |
| `tokenomics_writer_rows_total` | Counter | `stream`, `outcome` (`inserted`/`skipped`/`dead_lettered`) | What happened to rows the writer pulled off the stream. |
| `tokenomics_writer_insert_seconds` | Histogram | `stream` | ClickHouse insert latency per attempt (bisection on a rejection produces more than one attempt per flush). |
| `tokenomics_writer_pending_entries` | Gauge | `stream` | `XPENDING` summary count, sampled once per reclaim interval (30s). |
| `tokenomics_writer_reclaimed_total` | Counter | `stream` | Entries taken over from a dead consumer. |
| `tokenomics_celery_task_failures_total` | Counter | `task` | Incremented from Celery's `task_failure` signal -- the only thing that makes a broken beat task (`reconcile_smoke` included) visible, since `CELERY_RESULT_BACKEND = None` means nobody polls for the result. |

`ingest_stats:{tenant_id}:{hour}` in Redis is unrelated to all of the above --
it is a per-tenant billing/rollout-health hash the receiver has always
written and this plan deliberately leaves alone; a future usage-based billing
meter may read it.

### Request correlation

Every request gets an `X-Request-ID` (echoed from the caller if it sent one
and it looks safe, otherwise minted). It is on the response header, in every
log line produced while handling that request (`common.request_id`'s
contextvar, read by `common.logging.JsonFormatter`), and carried into the
Redis stream entry the OTLP receiver publishes (`rid` field) so the writer's
own log lines for a skipped or dead-lettered row can be traced back to the
export that produced it. "Tenant X says their 14:00 exports are missing" now
has a thread to pull: find the id in the receiver's access log (or ask the
customer, if their own proxy minted it and they can see it), grep the writer
logs for it.

### Error reporting

Setting `SENTRY_DSN` turns ERROR-level log records and unhandled exceptions
into Sentry events (`sentry-sdk[django,celery]`, installed via the optional
`sentry` extra -- `pip install -e ".[sentry]"` -- so a self-hoster who does
not want a third-party error sink pays nothing for it, not even the import).
Every event passes through the same PII scrubber the logs already use
(`common.logging.scrub_event`), so an exception message or traceback carrying
an email address or a bearer token is redacted before it leaves the process
-- consistent with invariant 9 (never collect prompt or code content):
Sentry gets stack traces and error strings, never a request body.
`SENTRY_ENVIRONMENT` tags events (default `self-hosted`); `traces_sample_rate`
is fixed at `0.0` -- this is error reporting, not a second tracing pipeline
layered on top of the pull-based metrics above.

### Alert rules

| Alert | Expression sketch | Why |
|---|---|---|
| Writer stalled | `increase(tokenomics_writer_rows_total{outcome="inserted"}[10m]) == 0 and tokenomics_queue_depth > 0` | Exports are being accepted but nothing is landing in ClickHouse. |
| Dead letters | `increase(tokenomics_writer_rows_total{outcome="dead_lettered"}[1h]) > 0` | Rows ClickHouse refused outright; inspect `otlp:dead:*` in Redis. |
| Queue backing up | `tokenomics_queue_depth > 0.5 * OTLP_QUEUE_MAX_DEPTH` | Halfway to the point where the receiver starts shedding with 503. |
| Shedding | `rate(tokenomics_otlp_exports_total{outcome=~"shed\|over_quota"}[5m]) > 0` | Laptops are buffering exports rather than delivering them. |
| Beat task failing | `increase(tokenomics_celery_task_failures_total[1d]) > 0` | A scheduled job -- `reconcile_smoke`, `relink-recent-prs`, a mirror -- broke silently until now. |
| Readiness | `/api/v1/health/ready` non-200 | A dependency (Postgres, Redis, ClickHouse) is down. |

None of these ship as provisioned Grafana dashboards or alert rules in this
repository -- that is deliberately out of scope here. This table is what an
operator wires into whatever alerting stack they already run.

## Data subject requests

Two owner-gated endpoints under `orgs/{slug}/settings/developers/{id}/`, plus
a self-service one, answer the export and erasure rights a GDPR (or
equivalent) data subject request asks for. All three read or act on
`tenants.Developer` -- the identity a session's telemetry is attributed to,
never a `User` login account, most of whom never sign in at all.

### Export

- `GET orgs/{slug}/me/export` -- any member whose login is resolved to a
  `Developer` (`User.developer`) can export their own data: a usage summary
  over the trailing 400 days (the fact-retention ceiling) built from the same
  `DEVELOPER_SUMMARY_SELF` query the dashboard's GDPR self-access carve-out
  uses, plus their own session/repo-context history from Postgres. A member
  with no resolved `Developer` (most logins) gets a 404 -- there is no
  individual row to export.
- `GET orgs/{slug}/settings/developers/{id}/export` -- the same shape, for an
  owner responding to a request on someone else's behalf (a support ticket, a
  works council request).

Both stream a single JSON document (`Content-Disposition: attachment`) built
by `tenants.export`.

### Erasure

`POST orgs/{slug}/settings/developers/{id}/erase` is owner-gated,
irreversible, and audited (`developer.erased`). It:

1. Anonymises the `Developer` row (a generated `erased-<hex>` tombstone
   display name, `excluded_from_reporting=True`), deletes their
   `DeveloperIdentity` rows (the raw git email / VCS login / Anthropic
   account UUID pairs -- these *are* the PII, not metadata about it), and
   deletes their `identity.User`/`identity.Account` rows if the identity
   spine had resolved one.
2. Deletes their Postgres session/repo-context rows
   (`ingest.Session`, cascading to `SessionInterval`).
3. Sweeps ClickHouse. `tenants.erasure` discovers every table that actually
   has a `developer_id` column at the moment it runs (`system.columns`),
   rather than a hand-maintained list -- a table shipped after this code was
   written is still covered. A table that also carries a cost column (chiefly
   `fact_api_request`) has its row **reassigned** to
   `attribution.buckets.UNALLOCATED` rather than deleted: CLAUDE.md invariant
   11 says shared and unattributed cost are rows, not nulls, and the money the
   organisation was actually charged must not vanish because the person who
   spent it exercised a privacy right. A table with no cost column (chiefly
   `fact_tool_decision`) has the row deleted outright.
4. Rebuilds the affected days' rollups (`analytics.tasks.rebuild`) from the
   now-reassigned fact tables, so `agg_developer_daily` and friends reflect
   the reassignment rather than a stale per-developer row.

**Deliberately out of scope**: `closed_period_fact` and `restatement` --
the signed-off financial ledger `attribution.periods.close_period` produces,
immutable everywhere else in this codebase. Whether (and how) to scrub a name
out of a closed month's ledger is a legal question -- data protection
obligations against financial record-keeping ones -- this code does not
resolve on its own; it leaves those two tables untouched rather than quietly
mutating an audited financial record. If a request specifically needs those
scrubbed, that is a manual, case-by-case decision today, not an automated one.

`metric_raw` carries a `developer_id` column but no cost column, so the sweep
deletes its rows for the erased developer outright, the same as
`fact_tool_decision`. `event_raw` has no `developer_id` column at all (it
predates identity resolution) and is not touched directly -- both tables
carry a 90-day TTL regardless (see "Retention TTLs" in the backup section
above), so whatever a sweep does not reach ages out on its own.
