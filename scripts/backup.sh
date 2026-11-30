#!/usr/bin/env bash
# Dump Postgres and ClickHouse into the shared `backups` volume as one
# timestamped, point-in-time pair.
#
# One stamp for both stores, not two independent ones: a restore drill (and a
# real restore) needs a Postgres dump and a ClickHouse backup taken at the
# same moment to be meaningful together, so this script -- not the scheduled
# `--profile ops` sidecars, which run on their own independent clocks -- is
# the path the drill and CI verify.
#
# The Redis AOF is deliberately not backed up here: it is the in-flight
# ingest buffer between the receiver and the writer, not a record of
# anything durable, and it is emptied by the writer within seconds under
# normal operation. Backing it up would capture at most a few seconds of
# telemetry that either already landed in ClickHouse or is about to.
#
# `pg_dump -Fc` (custom format), not plain SQL: it compresses, and
# `pg_restore` can then select or parallelise on restore, which a flat
# `.sql` file cannot.
#
# ClickHouse: a native `BACKUP DATABASE ...` (not per-table `SELECT ...
# FORMAT Native`) because a database-level backup carries materialised views
# and their target tables together -- the fact tables the views populate
# have no way to rebuild themselves from raw events after 0019 stopped
# backfilling them, so the MVs and their targets have to travel with the
# backup as one unit, not be reassembled from a table list by hand.
set -euo pipefail

BACKUP_ROOT="${BACKUP_ROOT:-/backups}"
BACKUP_KEEP="${BACKUP_KEEP:-14}"
COMPOSE_CMD="${COMPOSE_CMD:-docker compose}"
CLICKHOUSE_DATABASE="${CLICKHOUSE_DATABASE:-tokenomics}"
CLICKHOUSE_PASSWORD="${CLICKHOUSE_PASSWORD:-tokenomics}"

stamp=$(date -u +%Y%m%dT%H%M%SZ)
dir="$BACKUP_ROOT/$stamp"

# Postgres: exec'd inside the already-running `postgres` container, which
# connects to itself over the Unix socket (pg_hba's `local` rule is `trust`
# in the stock image) -- no password needed here, unlike the network
# connection the `backup-postgres` ops-profile sidecar makes.
# Quiesce everything that writes ClickHouse for the duration of the snapshot
# and its manifest counts. The receiver keeps answering 200 and the Redis
# streams absorb the pause (that buffer exists precisely so ingestion can
# survive a downstream stall -- see CLAUDE.md invariant 13); the writers and
# the mirror tasks catch up the moment they restart. Without this, rows land
# between BACKUP and the manifest count and every restore drill "fails" by
# exactly the amount of live traffic.
$COMPOSE_CMD stop otlp-writer otlp-writer-metrics worker beat >/dev/null
trap '$COMPOSE_CMD start otlp-writer otlp-writer-metrics worker beat >/dev/null' EXIT

$COMPOSE_CMD exec -T postgres sh -c "mkdir -p '$dir' && pg_dump -U tokenomics -Fc -f '$dir/postgres.dump' tokenomics"

# ClickHouse: native BACKUP to the `backups` disk defined in
# deploy/clickhouse/backups.xml, or to S3 when BACKUP_S3_URL is set. The
# password is passed as a CLI flag inside the container's own shell, never
# echoed or logged by this script.
if [ -n "${BACKUP_S3_URL:-}" ]; then
	ch_dest="S3('${BACKUP_S3_URL}/${stamp}/', '${BACKUP_S3_ACCESS_KEY:-}', '${BACKUP_S3_SECRET_KEY:-}')"
else
	ch_dest="Disk('backups', '${stamp}/')"
fi
$COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" --max_execution_time=600 \
	-q "BACKUP DATABASE $CLICKHOUSE_DATABASE TO $ch_dest SETTINGS compression_method='zstd'"

# MANIFEST: what a restore drill checks a restored scratch database against.
# A backup that silently dropped a table would otherwise look identical to
# one that did not until someone actually needed to restore it.
pg_tables=$($COMPOSE_CMD exec -T postgres psql -U tokenomics -d tokenomics -tAc \
	"select count(*) from information_schema.tables where table_schema='public'" | tr -d '[:space:]')

# Logical counts, not system.parts physical rows: a ReplacingMergeTree's
# physical rows shrink whenever a background merge collapses replaced
# versions, so a freshly restored scratch (whose parts merge on their own
# schedule) can legitimately hold fewer physical rows than the source did at
# snapshot time. `count() ... FINAL` on merging engines is merge-invariant;
# plain count() is exact for MergeTree once the writers are stopped.
ch_counts=$($COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" --max_execution_time=600 \
	-q "SELECT name, if(engine LIKE '%MergeTree' AND engine != 'MergeTree', 1, 0) FROM system.tables WHERE database='$CLICKHOUSE_DATABASE' AND name IN ('event_raw', 'metric_raw', 'fact_api_request', 'session_interval') FORMAT TSV" | \
	while IFS=$'\t' read -r table needs_final; do
		if [ "$needs_final" = "1" ]; then q="SELECT count() FROM $CLICKHOUSE_DATABASE.$table FINAL"; else q="SELECT count() FROM $CLICKHOUSE_DATABASE.$table"; fi
		n=$($COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" -q "$q")
		echo "$table	$n"
	done)

manifest=$(mktemp)
{
	echo "stamp=$stamp"
	echo "postgres_tables=$pg_tables"
	# `|| true`: a `while read` loop's exit status is the final (EOF) read's,
	# which is always non-zero -- without this, `set -e` would abort the
	# script on every run, including ones with rows to report.
	echo "$ch_counts" | while IFS=$'\t' read -r table rows; do
		[ -n "$table" ] && echo "clickhouse_${table}=${rows:-0}"
	done || true
} >"$manifest"
$COMPOSE_CMD exec -T postgres sh -c "cat > '$dir/MANIFEST'" <"$manifest"
rm -f "$manifest"

# Retention: prune from the postgres side, which has the shared volume
# mounted -- pruning from both containers on every run would race on the
# same directory listing.
$COMPOSE_CMD exec -T postgres sh -c "ls -1d '$BACKUP_ROOT'/*/ 2>/dev/null | sort | head -n -$BACKUP_KEEP | xargs -r rm -rf"

echo "backup OK $stamp"
