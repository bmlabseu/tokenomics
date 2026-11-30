#!/usr/bin/env bash
# Restore a backup produced by scripts/backup.sh.
#
#   scripts/restore.sh <stamp> --drill    Restore into scratch databases,
#                                         verify against the MANIFEST, drop
#                                         the scratch databases. Safe to run
#                                         any time; touches nothing live.
#
#   scripts/restore.sh <stamp>            Restore over the live databases.
#                                         Refuses without RESTORE_I_UNDERSTAND=1.
#
# The full restore stops the writer and web before touching Postgres or
# ClickHouse: pg_restore --clean drops and recreates objects while it runs,
# and a writer still inserting into a database mid-DROP is exactly the kind
# of corruption a restore is supposed to fix, not cause. Migrations run
# afterwards because the backup may predate a schema change that has since
# shipped -- restoring old rows into an old schema and then never migrating
# would leave the restored system unable to serve current code.
set -euo pipefail

if [ $# -lt 1 ]; then
	echo "usage: restore.sh <stamp> [--drill]" >&2
	exit 2
fi

stamp="$1"
shift
drill=0
if [ "${1:-}" = "--drill" ]; then
	drill=1
fi

BACKUP_ROOT="${BACKUP_ROOT:-/backups}"
COMPOSE_CMD="${COMPOSE_CMD:-docker compose}"
CLICKHOUSE_DATABASE="${CLICKHOUSE_DATABASE:-tokenomics}"
CLICKHOUSE_PASSWORD="${CLICKHOUSE_PASSWORD:-tokenomics}"
dir="$BACKUP_ROOT/$stamp"

if [ "$drill" = "1" ]; then
	pg_scratch="tokenomics_restore_${stamp}"
	ch_scratch="tokenomics_restore_${stamp}"

	# A trap, not a final step: a failed restore or a failed verify must not
	# leave a scratch database behind for the next drill to trip over.
	cleanup() {
		# Quoted: an unquoted identifier is folded to lowercase by Postgres,
		# which does not match a mixed-case stamp like ...T140637Z and leaves
		# the scratch database behind with DROP ... IF EXISTS silently
		# reporting nothing to drop.
		$COMPOSE_CMD exec -T postgres psql -U tokenomics -d postgres -c "DROP DATABASE IF EXISTS \"${pg_scratch}\"" >/dev/null 2>&1 || true
		$COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" --max_execution_time=600 \
			-q "DROP DATABASE IF EXISTS ${ch_scratch}" >/dev/null 2>&1 || true
	}
	trap cleanup EXIT

	$COMPOSE_CMD exec -T postgres createdb -U tokenomics "$pg_scratch"
	$COMPOSE_CMD exec -T postgres pg_restore -U tokenomics -d "$pg_scratch" "$dir/postgres.dump"

	$COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" --max_execution_time=600 \
		-q "RESTORE DATABASE ${CLICKHOUSE_DATABASE} AS ${ch_scratch} FROM Disk('backups', '${stamp}/')"

	$COMPOSE_CMD exec -T web python manage.py backup_verify \
		--stamp "$stamp" --postgres-db "$pg_scratch" --clickhouse-db "$ch_scratch"

	exit 0
fi

: "${RESTORE_I_UNDERSTAND:?refusing to restore over the live databases -- set RESTORE_I_UNDERSTAND=1 to proceed}"

echo "Stopping web, writers, worker and beat..."
$COMPOSE_CMD stop web otlp-writer otlp-writer-metrics worker beat

echo "Restoring Postgres from ${dir}/postgres.dump ..."
$COMPOSE_CMD exec -T postgres pg_restore -U tokenomics --clean --if-exists -d tokenomics "$dir/postgres.dump"

echo "Restoring ClickHouse from stamp ${stamp} ..."
$COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" --max_execution_time=600 \
	-q "DROP DATABASE IF EXISTS ${CLICKHOUSE_DATABASE}"
$COMPOSE_CMD exec -T clickhouse clickhouse-client --user tokenomics --password "$CLICKHOUSE_PASSWORD" --max_execution_time=600 \
	-q "RESTORE DATABASE ${CLICKHOUSE_DATABASE} FROM Disk('backups', '${stamp}/') SETTINGS allow_non_empty_tables=false"

echo "Applying migrations..."
$COMPOSE_CMD run --rm migrate

echo "Starting web, writers, worker and beat..."
$COMPOSE_CMD start web otlp-writer otlp-writer-metrics worker beat

echo "restore OK $stamp"
