"""The migration runner itself, without a server."""

from __future__ import annotations

import pytest

from analytics.ch_migrations import Migration, MigrationError, Runner, load, split_statements


class FakeClient:
    def __init__(self, applied: list[tuple[str, str]] | None = None) -> None:
        self.applied = applied or []
        self.commands: list[str] = []

    def command(self, sql, **_):
        self.commands.append(sql)

    def query(self, sql, **_):
        return type("R", (), {"result_rows": self.applied})()

    def insert(self, table, rows, **_):
        self.applied.extend(tuple(row) for row in rows)


def test_comments_and_quoted_semicolons_are_not_statement_boundaries():
    sql = """
    -- a comment; with a semicolon
    SELECT 'a;b' AS x;
    SELECT 1;
    """
    assert split_statements(sql) == ["SELECT 'a;b' AS x", "SELECT 1"]


def test_shipped_migrations_split_into_runnable_statements():
    for migration in load():
        statements = migration.statements()
        assert statements
        assert all(not s.startswith(";") for s in statements)


def test_migrations_are_ordered_and_uniquely_numbered():
    names = [migration.name for migration in load()]
    assert names == sorted(names)
    assert len({name.split("_")[0] for name in names}) == len(names)


def test_editing_an_applied_migration_is_refused():
    """The deployed schema must stay knowable.

    Silently re-running an edited file would leave two clusters with the same
    version number and different tables.
    """
    runner = Runner(FakeClient([("0001_initial.sql", "deadbeef")]), "tokenomics")

    with pytest.raises(MigrationError):
        runner.pending([Migration(name="0001_initial.sql", sql="SELECT 1")])


def test_a_migration_is_recorded_only_after_it_runs():
    client = FakeClient()
    runner = Runner(client, "tokenomics")

    assert runner.run([Migration(name="0001_initial.sql", sql="SELECT 1; SELECT 2;")]) == [
        "0001_initial.sql"
    ]
    assert runner.run([Migration(name="0001_initial.sql", sql="SELECT 1; SELECT 2;")]) == []
