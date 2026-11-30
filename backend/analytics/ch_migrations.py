"""Versioned ClickHouse schema migrations.

A materialised view cannot be ALTERed, so a schema change is create-new,
backfill, swap, drop -- a sequence that has to be written down and replayed in
order rather than re-run from a single schema file.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "clickhouse" / "migrations"

_NAME = re.compile(r"^\d{4}_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()[:16]

    def statements(self) -> list[str]:
        return split_statements(self.sql)


def split_statements(sql: str) -> list[str]:
    """Split a migration file into statements.

    clickhouse-connect sends one statement per request, so `--multiquery` is not
    available. Quote state is tracked because a `;` or `--` inside a string
    literal is not a boundary.
    """
    out: list[str] = []
    current: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(sql):
        char = sql[i]
        if quote:
            current.append(char)
            if char == "\\" and i + 1 < len(sql):
                current.append(sql[i + 1])
                i += 2
                continue
            if char == quote:
                quote = None
        elif char in "'`\"":
            quote = char
            current.append(char)
        elif char == "-" and sql[i : i + 2] == "--":
            end = sql.find("\n", i)
            i = len(sql) if end == -1 else end
            continue
        elif char == ";":
            out.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        i += 1

    tail = "".join(current).strip()
    if tail:
        out.append(tail)
    return [statement for statement in out if statement]


def load(directory: Path | None = None) -> list[Migration]:
    directory = directory or MIGRATIONS_DIR
    files = sorted(path for path in directory.glob("*.sql") if _NAME.match(path.name))
    if not files:
        raise MigrationError(f"No migrations found in {directory}")
    return [Migration(name=path.name, sql=path.read_text()) for path in files]


class Runner:
    """Applies pending migrations and records what it applied."""

    def __init__(self, ch, database: str | None = None) -> None:
        self.ch = ch
        # See ingest.tasks._insert's comment: a literal "tokenomics" default here
        # once silently coincided with settings and stops coinciding the
        # moment a deployment configures a different CLICKHOUSE_DATABASE.
        self.database = database or settings.CLICKHOUSE_DATABASE

    def bootstrap(self) -> None:
        self.ch.command(f"CREATE DATABASE IF NOT EXISTS {self.database}")
        self.ch.command(
            f"""
            CREATE TABLE IF NOT EXISTS {self.database}.schema_migrations
            (
                name       String,
                checksum   String,
                applied_at DateTime DEFAULT now()
            )
            ENGINE = MergeTree ORDER BY name
            """
        )

    def applied(self) -> dict[str, str]:
        rows = self.ch.query(
            f"SELECT name, checksum FROM {self.database}.schema_migrations"  # noqa: S608
        ).result_rows
        return dict(rows)

    def pending(self, migrations: list[Migration]) -> list[Migration]:
        applied = self.applied()
        out = []
        for migration in migrations:
            recorded = applied.get(migration.name)
            if recorded is None:
                out.append(migration)
            elif recorded != migration.checksum:
                # Editing an applied migration makes the deployed schema
                # unknowable. Add a new file instead.
                raise MigrationError(
                    f"{migration.name} changed after it was applied "
                    f"({recorded} -> {migration.checksum})"
                )
        return out

    def apply(self, migration: Migration) -> int:
        statements = migration.statements()
        for statement in statements:
            self.ch.command(self._rewrite(statement))
        # Recorded only after every statement succeeded: a half-applied file must
        # come back as pending, because ClickHouse has no DDL transaction.
        self.ch.insert(
            "schema_migrations",
            [[migration.name, migration.checksum]],
            column_names=["name", "checksum"],
            database=self.database,
        )
        return len(statements)

    def run(self, migrations: list[Migration]) -> list[str]:
        self.bootstrap()
        applied = []
        for migration in self.pending(migrations):
            self.apply(migration)
            applied.append(migration.name)
        return applied

    def _rewrite(self, statement: str) -> str:
        # Migrations name the production database explicitly so a stray
        # unqualified statement cannot land in whatever database the client
        # happens to be pointed at. Tests apply the same files to a throwaway
        # database, which is the only reason this substitution exists.
        if self.database == "tokenomics":
            return statement
        statement = re.sub(r"\btokenomics\.", f"{self.database}.", statement)
        return re.sub(r"(?<=DATABASE IF NOT EXISTS )tokenomics\b", self.database, statement)
