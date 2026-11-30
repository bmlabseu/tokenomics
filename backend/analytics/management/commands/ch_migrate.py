"""Apply pending ClickHouse migrations."""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from analytics import ch_migrations
from analytics.ch import write_client


class Command(BaseCommand):
    help = "Apply pending ClickHouse migrations from clickhouse/migrations"

    def add_arguments(self, parser):
        parser.add_argument("--database", default="tokenomics")
        parser.add_argument("--list", action="store_true", help="Show state and exit")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--fake",
            action="store_true",
            help="Record migrations as applied without running them",
        )

    def handle(self, *args, **options):
        database = options["database"]
        migrations = ch_migrations.load()
        # Connect to the server, not to the database: on a fresh cluster the
        # database is what migration 0001 creates.
        runner = ch_migrations.Runner(write_client(database="default"), database)

        try:
            runner.bootstrap()
            pending = runner.pending(migrations)
        except ch_migrations.MigrationError as exc:
            raise CommandError(str(exc)) from exc

        if options["list"]:
            applied = runner.applied()
            for migration in migrations:
                state = "applied" if migration.name in applied else "pending"
                self.stdout.write(f"  {state:8} {migration.name}")
            return

        if not pending:
            self.stdout.write("ClickHouse schema is up to date")
            return

        for migration in pending:
            if options["dry_run"]:
                self.stdout.write(f"would apply {migration.name}")
                continue
            if options["fake"]:
                runner.ch.insert(
                    "schema_migrations",
                    [[migration.name, migration.checksum]],
                    column_names=["name", "checksum"],
                    database=database,
                )
                self.stdout.write(f"faked {migration.name}")
                continue
            count = runner.apply(migration)
            self.stdout.write(f"applied {migration.name} ({count} statements)")
