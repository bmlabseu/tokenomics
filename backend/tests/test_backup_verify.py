"""`backup_verify` against a MANIFEST, with the two count functions stubbed.

No Docker and no real datastores here: the thing worth testing is the
comparison logic itself (exact match, which table a mismatch names, and that
an unrecognised table is a hard error rather than a skipped check), not
whether psycopg or clickhouse_connect can open a socket.
"""

from __future__ import annotations

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from analytics.management.commands import backup_verify


def _write_manifest(tmp_path, **fields) -> str:
    path = tmp_path / "MANIFEST"
    path.write_text("\n".join(f"{key}={value}" for key, value in fields.items()) + "\n")
    return str(path)


def test_matching_counts_report_success(tmp_path, monkeypatch, capsys):
    manifest = _write_manifest(
        tmp_path,
        stamp="20260101T000000Z",
        postgres_tables=5,
        clickhouse_event_raw=100,
        clickhouse_fact_api_request=40,
    )
    monkeypatch.setattr(backup_verify, "postgres_table_count", lambda database: 5)
    monkeypatch.setattr(
        backup_verify,
        "clickhouse_row_counts",
        lambda database, tables: {"event_raw": 100, "fact_api_request": 40},
    )

    call_command(
        "backup_verify",
        manifest=manifest,
        postgres_db="tokenomics_restore_x",
        clickhouse_db="tokenomics_restore_x",
    )

    out = capsys.readouterr().out
    assert "restore drill OK" in out
    assert "postgres 5 tables" in out
    assert "clickhouse 140 rows match" in out


def test_a_mismatched_table_names_itself_in_the_error(tmp_path, monkeypatch):
    manifest = _write_manifest(
        tmp_path,
        stamp="20260101T000000Z",
        postgres_tables=5,
        clickhouse_event_raw=100,
        clickhouse_fact_api_request=40,
    )
    monkeypatch.setattr(backup_verify, "postgres_table_count", lambda database: 5)
    # fact_api_request landed short -- the restore lost rows for that table.
    monkeypatch.setattr(
        backup_verify,
        "clickhouse_row_counts",
        lambda database, tables: {"event_raw": 100, "fact_api_request": 39},
    )

    with pytest.raises(CommandError, match="fact_api_request"):
        call_command(
            "backup_verify",
            manifest=manifest,
            postgres_db="tokenomics_restore_x",
            clickhouse_db="tokenomics_restore_x",
        )


def test_postgres_table_count_mismatch_is_also_an_error(tmp_path, monkeypatch):
    manifest = _write_manifest(tmp_path, stamp="20260101T000000Z", postgres_tables=5)
    monkeypatch.setattr(backup_verify, "postgres_table_count", lambda database: 4)
    monkeypatch.setattr(backup_verify, "clickhouse_row_counts", lambda database, tables: {})

    with pytest.raises(CommandError, match="postgres table count mismatch"):
        call_command(
            "backup_verify",
            manifest=manifest,
            postgres_db="tokenomics_restore_x",
            clickhouse_db="tokenomics_restore_x",
        )


def test_an_unrecognised_table_in_the_manifest_is_a_hard_error(tmp_path, monkeypatch):
    """A backup that silently starts including a table this command never learned to
    check must fail loudly, not skip verifying it and report success anyway."""
    manifest = _write_manifest(
        tmp_path,
        stamp="20260101T000000Z",
        postgres_tables=5,
        clickhouse_some_new_table=10,
    )
    monkeypatch.setattr(backup_verify, "postgres_table_count", lambda database: 5)
    monkeypatch.setattr(backup_verify, "clickhouse_row_counts", lambda database, tables: {})

    with pytest.raises(CommandError, match="some_new_table"):
        call_command(
            "backup_verify",
            manifest=manifest,
            postgres_db="tokenomics_restore_x",
            clickhouse_db="tokenomics_restore_x",
        )
