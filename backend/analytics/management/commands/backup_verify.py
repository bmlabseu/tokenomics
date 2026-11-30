"""Verify a restored scratch database against the backup it came from.

`scripts/restore.sh --drill` restores a Postgres dump and a ClickHouse
native backup into throwaway scratch databases and calls this command. A
restore that "succeeds" but silently drops rows -- a `pg_restore` that skips
an object it could not create, a ClickHouse `RESTORE` that only partially
applied -- looks identical to a clean one unless something counts what
landed. The MANIFEST written by `scripts/backup.sh` at backup time is that
count; comparing an exact match is correct here (not "close enough") because
the drill restores one point-in-time backup into an otherwise-idle database,
so a mismatch always means the restore lost or gained rows, never that the
live system moved on in the meantime. `scripts/backup.sh` stops the writers
and mirror tasks while it snapshots and counts, which is what makes the
manifest a fixed point rather than a moving one.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

# The fixed set of ClickHouse tables scripts/backup.sh records row counts
# for. Kept in sync with that script by hand (see plan 014's maintenance
# notes) rather than derived, so a MANIFEST entry for a table neither side
# has been taught about is a loud failure instead of a silently-skipped
# check -- the exact failure mode this command exists to catch.
KNOWN_CLICKHOUSE_TABLES = frozenset(
    {"event_raw", "metric_raw", "fact_api_request", "session_interval"}
)


def parse_manifest(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise CommandError(f"no MANIFEST at {path}")
    manifest: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        manifest[key.strip()] = value.strip()
    return manifest


def postgres_table_count(database: str) -> int:
    """Count public tables in `database` on the same Postgres server settings points at.

    A plain psycopg connection with the database name swapped, rather than
    registering a second Django connection alias: the scratch database is
    used for exactly one query and closed immediately, so there is nothing
    for Django's connection-pooling and per-request lifecycle to manage.
    """
    import psycopg

    cfg = settings.DATABASES["default"]
    with (
        psycopg.connect(
            dbname=database,
            user=cfg.get("USER"),
            password=cfg.get("PASSWORD"),
            host=cfg.get("HOST"),
            port=cfg.get("PORT") or None,
        ) as conn,
        conn.cursor() as cursor,
    ):
        cursor.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = %s",
            ("public",),
        )
        return cursor.fetchone()[0]


def clickhouse_row_counts(database: str, tables: Iterable[str]) -> dict[str, int]:
    """Logical row counts per table, matching how scripts/backup.sh counts.

    `count() ... FINAL` on merging engines rather than summing `system.parts`
    rows: a restored scratch merges its parts on its own schedule, so
    physical rows drift from the source's even when the data is identical --
    a ReplacingMergeTree that collapses re-mirrored versions is the loudest
    case. Logical counts are merge-invariant on both sides.
    """
    from analytics import ch

    tables = list(tables)
    if not tables:
        return {}
    client = ch.write_client()
    engines = dict(
        client.query(
            "SELECT name, engine FROM system.tables "
            "WHERE database = {database:String} AND name IN {tables:Array(String)}",
            parameters={"database": database, "tables": tables},
        ).result_rows
    )
    counts: dict[str, int] = {}
    for table in tables:
        engine = engines.get(table, "")
        final = " FINAL" if engine.endswith("MergeTree") and engine != "MergeTree" else ""
        counts[table] = int(
            client.query(f"SELECT count() FROM {database}.{table}{final}").result_rows[0][0]  # noqa: S608
        )
    return counts


class Command(BaseCommand):
    help = "Compare a restored scratch database's row counts to its backup's MANIFEST."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--stamp", help="Backup stamp (used to find the MANIFEST).")
        parser.add_argument("--postgres-db", required=True, help="Scratch Postgres database name.")
        parser.add_argument(
            "--clickhouse-db", required=True, help="Scratch ClickHouse database name."
        )
        parser.add_argument(
            "--manifest",
            help="Explicit path to a MANIFEST file. Defaults to <backups-root>/<stamp>/MANIFEST.",
        )
        parser.add_argument(
            "--backups-root",
            default="/backups",
            help="Root the MANIFEST lives under when --manifest is not given.",
        )

    def handle(self, *args, **options) -> None:
        manifest_path = options["manifest"]
        if manifest_path is None:
            if not options["stamp"]:
                raise CommandError("either --manifest or --stamp is required")
            manifest_path = Path(options["backups_root"]) / options["stamp"] / "MANIFEST"
        manifest = parse_manifest(Path(manifest_path))

        if "postgres_tables" not in manifest:
            raise CommandError("MANIFEST has no postgres_tables entry")
        expected_pg = int(manifest["postgres_tables"])

        expected_ch: dict[str, int] = {}
        for key, value in manifest.items():
            if not key.startswith("clickhouse_"):
                continue
            expected_ch[key[len("clickhouse_") :]] = int(value)

        unknown = sorted(set(expected_ch) - KNOWN_CLICKHOUSE_TABLES)
        if unknown:
            raise CommandError(
                "MANIFEST references table(s) this command does not know how to verify: "
                + ", ".join(unknown)
            )

        actual_pg = postgres_table_count(options["postgres_db"])
        if actual_pg != expected_pg:
            raise CommandError(
                f"postgres table count mismatch: expected {expected_pg} tables, got {actual_pg}"
            )

        actual_ch = clickhouse_row_counts(options["clickhouse_db"], expected_ch.keys())
        mismatches = [
            f"{table} (expected {expected}, got {actual_ch.get(table, 0)})"
            for table, expected in sorted(expected_ch.items())
            if actual_ch.get(table, 0) != expected
        ]
        if mismatches:
            raise CommandError("clickhouse row count mismatch: " + ", ".join(mismatches))

        self.stdout.write(
            self.style.SUCCESS(
                f"restore drill OK: postgres {actual_pg} tables, "
                f"clickhouse {sum(expected_ch.values())} rows match"
            )
        )
