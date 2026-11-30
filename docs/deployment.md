# Deployment

`docker compose up -d` against the base `docker-compose.yml` is a supported
deployment, not a fallback — it runs `config.settings.prod`, binds every port
to `127.0.0.1`, and refuses to start on a guessed secret. This page is what an
operator needs beyond the [Quick start](../README.md#quick-start): the shape
of the thing, the environment it needs, how to put TLS in front of it, first
start, upgrades, backups, health checks and FOCUS export storage. Connecting
GitHub, GitLab or Bitbucket is its own page: [`code-hosts.md`](code-hosts.md).
Backups, metrics and alerting are covered in depth in
[`operations.md`](operations.md); this page only says which of that is
required to go live.

## Shape

Three stateful datastores, six application processes, one migration job —
all from `docker-compose.yml`:

| Service | Stateful | What it does |
|---|---|---|
| `postgres` | Yes (`pgdata` volume) | The control plane: tenants, ingest keys, developer identities, connectors, closed periods. |
| `redis` | Append-only, but not a backup (see [Backups](#backups)) | The buffer between the OTLP receiver and the ClickHouse writer. |
| `clickhouse` | Yes (`chdata` volume) | The fact store: raw events, derived cost facts, rollups. |
| `migrate` | No | Runs Postgres then ClickHouse migrations to completion, then exits. Everything else waits on it. |
| `web` | No | ASGI (uvicorn, `--workers N`), serves the API and OTLP receiver. |
| `frontend` | No | nginx: serves the built SPA and reverse-proxies `/api/`, `/v1/`, `/accounts/`, `/admin/`, `/static/` to `web` so the SPA and API share one origin (the session cookie is `SameSite=Lax`; splitting origins would mean CORS with credentials instead). |
| `otlp-writer` | No | Drains the `events` Redis stream into ClickHouse in batches. |
| `otlp-writer-metrics` | No | The same binary, draining the separate `metrics` stream — Claude Code's token and cost figures arrive on this stream alone. Omitting this container leaves the receiver accepting metrics into a queue nothing ever drains, with no error anywhere. |
| `worker` | No | Celery, queues `default,vcs,identity,backfill`. |
| `beat` | No | Celery beat, database-backed schedule (connector sync, reconciliation, monthly close, backups). |

## Minimum production env

The base compose file refuses to start without these — no default is safe to
guess for a stranger's first run:

- `DJANGO_SECRET_KEY` — `python -c "import secrets; print(secrets.token_urlsafe(50))"`
- `POSTGRES_PASSWORD`, `CLICKHOUSE_PASSWORD`

Everything else has a default, but these stop mattering the moment the
deployment is reachable from anywhere but `localhost`:

- `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `PUBLIC_BASE_URL` — the domain
  this deployment is actually served from. Every code-host callback URL and
  every link in an invitation email is built from `PUBLIC_BASE_URL`.
- `CRYPTOGRAPHY_KEYS` — envelope-encrypts every stored credential (connector
  API keys, GitLab OAuth secrets). Required before connecting a connector or
  a code host; nothing enforces it earlier, so a deployment can run for a
  while before this is noticed missing. Generate with
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- Mail (`EMAIL_HOST` and friends) — required the moment self-serve signup or
  an invitation tries to send, because `ACCOUNT_EMAIL_VERIFICATION` is
  `"mandatory"` in production.
- `NUM_PROXIES` — DRF's throttle reads `REMOTE_ADDR` unless told how many
  proxies sit in front of it; get this wrong and every user behind one
  corporate NAT, or behind the edge load balancer alone, shares a throttle
  bucket.

`.env.example` documents every variable the application reads, grouped by
when it matters, including the ingest, metrics and FOCUS-storage knobs this
page does not repeat.

## TLS termination

Terminate TLS in front of `frontend`, never in front of `web` directly, and
never publish `web:8000` to anything but `127.0.0.1` (the base compose file
already restricts every port this way). `frontend`'s nginx is what applies
the security headers and CSP and proxies `/api/`, `/v1/`, `/accounts/` and
`/admin/` to `web` — bypassing it reaches the API with none of that, and lets
a caller skip nginx's own body-size cap.

## First start

```bash
docker compose run --rm migrate      # applies Postgres, then ClickHouse
docker compose up -d
docker compose exec web python manage.py provision_tenant \
  --slug acme --name "Acme, Inc" --shape organisation --owner-email cto@acme.example
```

`provision_tenant` is the design-partner path, before self-serve signup: it
creates a tenant and its owner and prints a generated password once, the same
way an ingest key is shown once and never stored in plaintext. There is no
password-reset flow yet, so write it down. Pass `--attach` to add a new
tenant to an email address that already has an account, instead of refusing
it as a possible typo.

## Upgrades

Materialised views do not backfill
([`0019_facts_are_not_claude_only.sql`](../clickhouse/migrations/0019_facts_are_not_claude_only.sql)):
a schema change to a rollup changes what lands from the next insert onward,
not history. Upgrading while the writers are live risks them inserting
against a schema `migrate` has not applied yet, so the order is:

1. Stop `otlp-writer` and `otlp-writer-metrics` (they buffer in Redis while
   stopped; nothing is lost).
2. `docker compose run --rm migrate`.
3. Start `otlp-writer` and `otlp-writer-metrics` back up.
4. Roll `web`, `worker`, `beat` and `frontend`.

`docs/operations.md` covers the scripted, rehearsed version of the backup
half of a release (`make backup` before step 2, so an upgrade that goes wrong
has a pre-upgrade point to restore to).

## Backups

Postgres is the control plane; ClickHouse is 400 days of billing-grade facts
and their rollups. Both are a single container on a named volume with no
replica — losing the disk loses every tenant's spend history. Full detail,
retention, the paired-stamp format, S3 shipping and the rehearsed restore
drill live in [`operations.md`](operations.md#backup-and-restore); in short:

```bash
make backup                    # one paired, stamped Postgres + ClickHouse backup
docker compose --profile ops up -d   # nightly, unattended (BACKUP_KEEP prunes)
```

Interim manual commands, if you are not using the scripts:
`pg_dump -Fc -f postgres.dump tokenomics`, and ClickHouse's own
`BACKUP DATABASE tokenomics TO Disk('backups', '<stamp>/')`.

A single container on a named volume with no replica is also the reason a
least-privilege read user and encryption at rest are worth doing before this
deployment holds real tenant history, not after: see
[`clickhouse-production.md`](clickhouse-production.md).

## Health

| Endpoint | Answers | Notes |
|---|---|---|
| `GET /api/v1/health` | Is this process alive? | Always `200`; a container orchestrator restarting on this failing is restarting on nothing. |
| `GET /api/v1/health/ready` | Can it serve? | Checks Postgres, Redis and ClickHouse; `200` all healthy, `503` with `{"status": "degraded", "checks": {...}}` naming which dependency failed otherwise. Point a load balancer's health check here, never at `/health`. |

## Object storage for FOCUS

Object storage is optional. `POST /focus/export` is the only feature that
touches it, and it works with these blank too: `FocusExportView` checks
`storage.config().configured` itself and, when it is not, streams the
rendered CSV or Parquet body straight back to the caller with a
`Content-Disposition` header instead of a 503. Configuring storage upgrades
the same export to an upload -- the response becomes JSON with the object's
`s3://` location rather than the file itself -- which is the better shape
for a script or a scheduled pull, but it is never required to get the data
out. S3-compatible: AWS S3, or MinIO as a self-hosted option if you would
rather not depend on a cloud account for a self-hosted deployment (the dev
compose overlay, `docker-compose.dev.yml`, runs one, so the upload path is
exercised on a laptop too, not only the fallback).

`FOCUS_S3_ENDPOINT`, `FOCUS_S3_BUCKET`, `FOCUS_S3_REGION` (default
`us-east-1`), `FOCUS_S3_ACCESS_KEY`, `FOCUS_S3_SECRET_KEY`,
`FOCUS_S3_SESSION_TOKEN` (only for temporary/STS credentials),
`FOCUS_S3_PREFIX` (default `focus`, so one bucket can serve multiple
deployments).
