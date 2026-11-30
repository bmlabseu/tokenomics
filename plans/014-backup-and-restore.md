# Plan 014: Nightly backups of Postgres and ClickHouse with a rehearsed restore

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- docker-compose.yml docker-compose.dev.yml deploy Makefile scripts/backup.sh scripts/restore.sh docs/operations.md .github/workflows/ci.yml backend/analytics/management/commands/backup_verify.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: LOW
- **Depends on**: none
- **Category**: dx (operations)
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

Postgres (tenants, ingest keys, developer identities, closed periods), Redis
(the in-flight ingest buffer) and ClickHouse (400 days of billing-grade facts,
1095 days of rollups) each run as a single container on a local named volume.
There is no replica, no dump job, no snapshot hook, and no restore procedure
anywhere in the repo — a search for `backup`, `restore` or `pg_dump` across
`README.md`, `CLAUDE.md`, `docs/`, `deploy/`, `scripts/` and the `Makefile`
finds nothing. Losing the VM's disk loses every tenant's spend history and the
control plane with no documented recovery. It is also the first question a
customer's security review asks.

After this plan: a `backup` compose service (profile `ops`) writes a
`pg_dump` custom-format archive and a ClickHouse native `BACKUP` to a
`backups` volume (or an S3 endpoint when configured) on a schedule, keeps the
last N, and a `make restore-drill` target restores both into scratch
databases and compares row counts — run in CI weekly so the procedure cannot
rot. `docs/operations.md` documents the drill.

## Current state

`docker-compose.yml:39-95` — the three datastores:

```yaml
  postgres:
    image: postgres:17-alpine
    environment:
      POSTGRES_USER: tokenomics
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-tokenomics}
      POSTGRES_DB: tokenomics
    volumes:
      - pgdata:/var/lib/postgresql/data
  ...
  redis:
    image: redis:7-alpine
    # Redis holds the ingest buffer between the receiver and the ClickHouse
    # writer. appendonly means a restart does not drop a backlog that laptops
    # have already been told we accepted.
    command: ["redis-server", "--appendonly", "yes", "--maxmemory-policy", "noeviction"]
    volumes:
      - redisdata:/data
  ...
  clickhouse:
    image: clickhouse/clickhouse-server:24.8-alpine
    environment:
      CLICKHOUSE_DB: tokenomics
      CLICKHOUSE_USER: tokenomics
      CLICKHOUSE_PASSWORD: ${CLICKHOUSE_PASSWORD:-tokenomics}
      CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT: "1"
    volumes:
      - chdata:/var/lib/clickhouse
```

and `:195-198`:

```yaml
volumes:
  pgdata:
  redisdata:
  chdata:
```

`docker-compose.dev.yml:37-47` mounts `deploy/clickhouse/dev-config.xml` into
`/etc/clickhouse-server/config.d/dev.xml` and `dev-users.xml` into
`users.d/` — the only ClickHouse config files in the repo (`find deploy -type f`
→ `deploy/clickhouse/dev-config.xml`, `deploy/clickhouse/dev-users.xml`). The
base compose mounts no config, so a production ClickHouse runs stock config
and has **no `backups` disk defined**, which native `BACKUP ... TO Disk(...)`
requires.

What must survive, from `clickhouse/migrations/0001_initial.sql`:

```
0001_initial.sql:47:ENGINE = MergeTree            -- event_raw
0001_initial.sql:54:TTL toDateTime(ts) + INTERVAL 90 DAY
0001_initial.sql:74:ENGINE = MergeTree            -- metric_raw
0001_initial.sql:77:TTL toDateTime(ts) + INTERVAL 90 DAY;
0001_initial.sql:127:ENGINE = MergeTree           -- fact_api_request
0001_initial.sql:130:TTL toDateTime(ts) + INTERVAL 400 DAY;
```

and `0005_rollups.sql` — six `AggregatingMergeTree` rollups with
`TTL day + INTERVAL 1095 DAY`. Materialised views do not backfill
(`0019_facts_are_not_claude_only.sql:18-19`), so a restored raw table does not
regenerate facts: **facts and rollups must be in the backup**, not recomputed.

The migration job, `Dockerfile:47-57` (`tokenomics-entrypoint migrate`), applies
Postgres migrations, `ch_migrate`, and creates the Redis consumer groups; it
is what a restored environment runs before serving.

`Makefile:17-19` — every target composes with the dev overlay:

```make
COMPOSE := env -u DATABASE_URL -u REDIS_URL -u CLICKHOUSE_HOST -u CLICKHOUSE_USER \
	-u CLICKHOUSE_PASSWORD -u DJANGO_SECRET_KEY \
	docker compose -f docker-compose.yml -f docker-compose.dev.yml
```

Targets use `## comment` help strings (`Makefile:31-32` greps them). Existing
smoke-test pattern for "does the deployed stack behave": `backend/tests/test_smoke_deploy.py`
and the compose job in `.github/workflows/ci.yml` (`compose:` job runs
`docker compose up -d --build`, waits for health, then
`docker compose exec -T web python manage.py ci_otlp_smoke`).

Repo conventions: shell scripts do not exist yet under `scripts/` for ops
(`scripts/` holds `claude-local.py` and `demo-video/`); use `#!/usr/bin/env bash`,
`set -euo pipefail`, why-comments. Docs match `docs/adding-an-agent.md`'s tone.
No new Python dependencies; `pg_dump` comes from the `postgres:17-alpine`
image and `clickhouse-client` from the ClickHouse image — run each inside its
own container via `docker compose exec`, so the backup service needs no
tooling of its own beyond `sh`, `docker` is *not* needed inside it.

## Commands you will need

| Purpose | Command | Expected |
|---|---|---|
| Stack | `make stack` | all services healthy |
| Backup | `make backup` | `backups/<UTC timestamp>/{postgres.dump,clickhouse/}` created; exit 0 |
| Drill | `make restore-drill` | `restore drill OK: postgres N tables, clickhouse M rows match` |
| Tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_backup_verify.py -q` | pass |
| Lint | `make lint` | clean |

## Scope

**In scope**:
- `docker-compose.yml` (a `backups` named volume mounted into `postgres` and `clickhouse` at `/backups`; the `backup` service under `profiles: [ops]`)
- `deploy/clickhouse/backups.xml` (new; the `backups` disk + `allowed_disk`), mounted by both compose files
- `scripts/backup.sh`, `scripts/restore.sh` (new)
- `Makefile` (`backup`, `restore`, `restore-drill` targets)
- `backend/analytics/management/commands/backup_verify.py` (new: compares a restored scratch database to the live one)
- `backend/tests/test_backup_verify.py` (new)
- `.github/workflows/ci.yml` (a step in the `compose` job running the drill)
- `docs/operations.md` ("Backup and restore" section; create if absent — plan 013 may create it first)
- `.env.example` (the backup variables)

**Out of scope**:
- Replication / HA for any datastore.
- Redis: the AOF is a buffer, not a backup — document that; do not back it up.
- Object-storage upload beyond an optional `BACKUP_S3_URL` passthrough for ClickHouse (`BACKUP ... TO S3(...)`) and an `aws s3 cp`/`rclone` hint in docs; no new service.
- Changing retention TTLs or any migration.

## Git workflow

- Branch: `advisor/014-backup-and-restore`
- Commits per step; subject e.g. `feat(ops): nightly Postgres and ClickHouse backups with a restore drill`.
- No AI attribution trailers. No push/PR unless instructed.

## Steps

### Step 1: A `backups` disk for ClickHouse

Create `deploy/clickhouse/backups.xml`:

```xml
<?xml version="1.0"?>
<!--
  Native BACKUP/RESTORE needs a disk it is allowed to write to; stock config
  defines none, so a production server cannot be backed up until this is
  mounted. Kept separate from dev-config.xml because it applies to every
  deployment, not only laptops.
-->
<clickhouse>
    <storage_configuration>
        <disks>
            <backups>
                <type>local</type>
                <path>/backups/clickhouse/</path>
            </backups>
        </disks>
    </storage_configuration>
    <backups>
        <allowed_disk>backups</allowed_disk>
        <allowed_path>/backups/clickhouse/</allowed_path>
    </backups>
</clickhouse>
```

In `docker-compose.yml`, add `backups:` to `volumes:`, and to `clickhouse`:
`- backups:/backups` and `- ./deploy/clickhouse/backups.xml:/etc/clickhouse-server/config.d/backups.xml:ro`;
to `postgres`: `- backups:/backups`. (The dev overlay's own ClickHouse
`volumes:` list replaces the base list — check `docker-compose.dev.yml:44-47`
— so add the same two mounts there too.) Add `make ch-config-check`-style
validation: that target parses `dev-config.xml`; extend it to also parse
`backups.xml` (read the target at `Makefile:81-85`).

**Verify**: `make ch-config-check` → OK; `make stack`; `docker compose exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" -q "SELECT name FROM system.disks"` → includes `backups`.

### Step 2: `scripts/backup.sh`

`#!/usr/bin/env bash`, `set -euo pipefail`. Inputs via env with defaults:
`BACKUP_ROOT=/backups`, `BACKUP_KEEP=14`, `COMPOSE_CMD` (default
`docker compose`), `CLICKHOUSE_DATABASE` (default `tokenomics`). Steps:

1. `stamp=$(date -u +%Y%m%dT%H%M%SZ)`; `dir=$BACKUP_ROOT/$stamp`.
2. Postgres: `$COMPOSE_CMD exec -T postgres sh -c "mkdir -p $dir && pg_dump -U tokenomics -Fc -f $dir/postgres.dump tokenomics"`.
3. ClickHouse: `$COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" -q "BACKUP DATABASE $CLICKHOUSE_DATABASE TO Disk('backups', '$stamp/') SETTINGS compression_method='zstd'"` — or, when `BACKUP_S3_URL` is set, `TO S3('$BACKUP_S3_URL/$stamp/', '$BACKUP_S3_ACCESS_KEY', '$BACKUP_S3_SECRET_KEY')` (pass through env; never echo). Native BACKUP of a database includes tables, materialised views and their target tables, which is why it is used instead of per-table `SELECT ... FORMAT Native` dumps.
4. Write `$dir/MANIFEST` with the stamp, Postgres table count (`psql -tAc "select count(*) from information_schema.tables where table_schema='public'"`), and ClickHouse per-table row counts for `event_raw, metric_raw, fact_api_request, session_interval` (`SELECT table, sum(rows) FROM system.parts WHERE database='$CLICKHOUSE_DATABASE' AND active GROUP BY table`).
5. Retention: delete the oldest directories beyond `BACKUP_KEEP` (Postgres side has the volume mounted; do the pruning there with `ls -1d $BACKUP_ROOT/*/ | sort | head -n -$BACKUP_KEEP | xargs -r rm -rf`).
6. Print one line: `backup OK <stamp>`.

Why-comment at the top: why the AOF is not included; why `-Fc` (parallel,
selective restore); why native BACKUP.

**Verify**: `make backup` (Step 4 wires it) → `backup OK …`; `docker compose exec -T postgres ls /backups` → the stamp directory with `postgres.dump` and `MANIFEST`; `docker compose exec -T clickhouse ls /backups/clickhouse` → the stamp.

### Step 3: `scripts/restore.sh` and the verification command

`restore.sh <stamp> [--drill]`:

- Without `--drill`: **refuses to run unless `RESTORE_I_UNDERSTAND=1`** — it
  stops `web`, both writers, `worker`, `beat` (`docker compose stop …`), runs
  `pg_restore -U tokenomics --clean --if-exists -d tokenomics $dir/postgres.dump`, then
  `RESTORE DATABASE $CLICKHOUSE_DATABASE FROM Disk('backups', '$stamp/') SETTINGS allow_non_empty_tables=false` after `DROP DATABASE`, then runs the `migrate` job (`docker compose run --rm migrate`) and starts the services. Why: the writer must not insert into a database being replaced, and migrations may have advanced since the backup.
- With `--drill`: restores into scratch names — Postgres `tokenomics_restore_<stamp>` (`createdb` + `pg_restore -d`), ClickHouse `tokenomics_restore_<stamp>` via `RESTORE DATABASE tokenomics AS tokenomics_restore_<stamp> FROM Disk(...)` — then runs `python manage.py backup_verify --stamp <stamp> --postgres-db tokenomics_restore_<stamp> --clickhouse-db tokenomics_restore_<stamp>` inside `web`, and drops both scratch databases afterwards (`trap` so they are dropped on failure too).

`backend/analytics/management/commands/backup_verify.py`: reads the MANIFEST
from `/backups/<stamp>/MANIFEST` (mount `backups` read-only into `web` for
this: add `- backups:/backups:ro` to `web` in compose), connects to the scratch
Postgres via a second `DATABASE_URL` built from settings with the db name
swapped (use `django.db.connections` with a copied alias — see how
`config/settings/base.py` builds `DATABASES` from `env.db()`), counts
`information_schema.tables`, connects to the scratch ClickHouse database with
`analytics.ch.write_client(database=<scratch>)`, sums rows per table from
`system.parts`, and compares to the MANIFEST; mismatch → `CommandError`
listing table, expected, got. Exact-match is correct because the drill
restores a point-in-time backup into an idle scratch database. Print
`restore drill OK: postgres N tables, clickhouse M rows match`.

Tests, `backend/tests/test_backup_verify.py` (no Docker; Postgres + ClickHouse
harness): write a MANIFEST into `tmp_path`, point the command at it with
`--manifest`, monkeypatch its two count functions to return matching / one
mismatched value; assert success output and `CommandError` with the table
name respectively. Third test: a MANIFEST with an unknown table is a hard
error, not ignored (a backup that silently omits a table is the failure this
exists to catch).

**Verify**: `.venv/bin/pytest backend/tests/test_backup_verify.py -q` → `3 passed`.

### Step 4: Makefile, compose service, env

Makefile:

```make
.PHONY: backup
backup: ## Dump Postgres and ClickHouse into the backups volume (keeps BACKUP_KEEP)
	COMPOSE_CMD="$(COMPOSE)" scripts/backup.sh

.PHONY: restore-drill
restore-drill: ## Restore the newest backup into scratch databases and verify row counts
	COMPOSE_CMD="$(COMPOSE)" scripts/restore.sh "$$($(COMPOSE) exec -T postgres ls -1 /backups | sort | tail -1)" --drill

.PHONY: restore
restore: ## Restore a backup over the live databases: make restore STAMP=... RESTORE_I_UNDERSTAND=1
	COMPOSE_CMD="$(COMPOSE)" scripts/restore.sh "$(STAMP)"
```

Compose: a `backup` service under `profiles: ["ops"]` using the `postgres:17-alpine`
image (it has `pg_dump`, `psql` and `sh`), with the `backups` volume, the
`docker.sock`? **No** — the script uses `docker compose exec` from the host;
inside compose, the scheduled variant instead runs `pg_dump` directly against
`postgres:5432` and `clickhouse-client` is not in that image. So: two
lightweight services under the profile — `backup-postgres` (postgres image,
`pg_dump -h postgres …` on a loop with `sleep 86400`) and `backup-clickhouse`
(the ClickHouse image, `clickhouse-client -h clickhouse … -q "BACKUP …"` on the
same loop) — each writing to `/backups/<stamp>` and the Postgres one owning
retention. Keep `scripts/backup.sh` as the on-demand/host path and make the
services call the same commands (factor the two one-liners into
`scripts/backup-postgres.sh` and `scripts/backup-clickhouse.sh` mounted into
the services) so there is one implementation. Document `docker compose --profile ops up -d`.

`.env.example`: add `BACKUP_KEEP=14`, `BACKUP_S3_URL=`, `BACKUP_S3_ACCESS_KEY=`,
`BACKUP_S3_SECRET_KEY=` with comments.

**Verify**: `make backup` → `backup OK`; `make restore-drill` → `restore drill OK …`; `docker compose --profile ops config --services` lists the two backup services.

### Step 5: CI drill

In `.github/workflows/ci.yml` `compose` job, after the `ci_otlp_smoke` step:

```yaml
      # A backup nobody has restored is a hope, not a backup. The drill
      # restores into scratch databases and compares row counts to the
      # manifest, so a change that breaks BACKUP/RESTORE fails here.
      - name: Backup and restore drill
        run: |
          make backup
          make restore-drill
```

**Verify**: YAML parses; the local run of the two commands passes.

### Step 6: `docs/operations.md`

Add a "Backup and restore" section: what is backed up and what is not (Redis
AOF — why), where backups land, how to schedule (`--profile ops`), how to ship
off-box (S3 variables, or `rclone` the `backups` volume), the restore
procedure (stop writers → restore → migrate → start), the drill, and the RPO
implied by a nightly schedule (≤ 24 h of facts; the Redis buffer holds at
most what laptops exported since the last writer flush).

**Verify**: `grep -c "RESTORE_I_UNDERSTAND" docs/operations.md` → ≥ 1.

## Test plan

- `backend/tests/test_backup_verify.py` — 3 tests (match, mismatch names the table, unknown table is an error); pattern: any `call_command`-based test in `backend/tests/test_smoke_deploy.py`.
- The drill itself is the integration test, run locally in Step 4 and in CI in Step 5.
- `make lint` covers the new management command; shell scripts: `bash -n scripts/*.sh`.

## Done criteria

- [ ] `make backup` and `make restore-drill` both exit 0 on `make stack`
- [ ] `docker compose exec -T clickhouse clickhouse-client … -q "SELECT name FROM system.disks"` includes `backups`
- [ ] `backend/tests/test_backup_verify.py` passes; `make lint`, `make test` pass
- [ ] `.github/workflows/ci.yml` `compose` job contains the drill step and parses
- [ ] `docs/operations.md` has the "Backup and restore" section; `.env.example` has the `BACKUP_*` variables
- [ ] No secret values in any committed file; only in-scope files modified; `plans/README.md` updated

## STOP conditions

- Excerpts in "Current state" do not match.
- ClickHouse 24.8 refuses `BACKUP DATABASE … TO Disk('backups', …)` with the XML above (check `docker compose logs clickhouse` for a config error) — report the exact error rather than switching to `clickhouse-backup`.
- `RESTORE DATABASE tokenomics AS <other>` is unsupported in this ClickHouse version — report; the fallback is restoring into a scratch *server* which is out of scope.
- The `backups` volume cannot be mounted into `web` read-only without changing the `x-app` anchor for every service — mount it on `web` only via an explicit `volumes:` on that service.
- `pg_restore --clean` against the live database is needed for anything other than the documented full restore.

## Maintenance notes

- New ClickHouse tables are included automatically (database-level BACKUP);
  new Postgres tables likewise. The MANIFEST's per-table row list is a fixed
  set — extend it when a new fact table becomes load-bearing.
- Plan 013 should export `tokenomics_backup_last_success_timestamp` from the backup
  services (a `--metrics` textfile or a tiny push) so "no backup for 2 days"
  can alert.
- Retention TTLs mean a backup older than 90 days contains raw rows the live
  system has already dropped; restoring it resurrects them until the next
  TTL merge. Document if a customer asks about retention guarantees.
- Reviewer: check that no script `echo`es `$BACKUP_S3_SECRET_KEY` or the
  ClickHouse password, and that `set -x` is never enabled.
