"""agent/readers/local_usage.py's Copilot CLI session-store source (5a).

Pins the semantics the plan calls out for `~/.copilot/session-store.db`:
input is cache-INCLUSIVE so the reader must emit the uncached remainder,
floored at 0; the optional-column SELECT ladder must degrade gracefully on
an older schema that lacks `initiator`/`total_nano_aiu`; and a compaction
row's output is the one case that is billed from this store rather than
from `events.jsonl`.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

READER_PATH = Path(__file__).resolve().parents[2] / "agent" / "readers" / "local_usage.py"


def _load_reader():
    spec = importlib.util.spec_from_file_location(
        "tokenomics_local_usage_reader_store", READER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reader = _load_reader()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(reader, "SPOOL_PATH", tmp_path / "state" / "reader-spool.jsonl")
    monkeypatch.setattr(reader, "WATERMARKS_DIR", tmp_path / "state" / "readers")
    monkeypatch.setenv("TOKENOMICS_COPILOT_VSCODE_HOME", str(tmp_path / "no-such-vscode-home"))
    yield


def _make_store_db(path: Path, *, with_optional_columns: bool) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, created_at TEXT)"
    )
    columns = "id INTEGER PRIMARY KEY, session_id TEXT, model TEXT, input_tokens INTEGER, "
    columns += "cache_read_tokens INTEGER, cache_write_tokens INTEGER, "
    columns += "reasoning_tokens INTEGER, created_at TEXT"
    if with_optional_columns:
        columns += ", total_nano_aiu INTEGER, request_multiplier REAL, "
        columns += "initiator TEXT, output_tokens INTEGER"
    conn.execute(f"CREATE TABLE assistant_usage_events ({columns})")
    conn.commit()
    conn.close()


def _insert_session(conn, session_id, repository="https://github.com/acme/billing.git"):
    conn.execute(
        "INSERT INTO sessions (id, cwd, repository, created_at) VALUES (?, ?, ?, ?)",
        (session_id, "/home/dev/billing", repository, "2026-08-01T00:00:00Z"),
    )


def test_cache_inclusive_input_is_reduced_to_the_uncached_remainder(tmp_path, monkeypatch):
    db_path = tmp_path / "session-store.db"
    _make_store_db(db_path, with_optional_columns=True)
    conn = sqlite3.connect(str(db_path))
    _insert_session(conn, "sess-1")
    conn.execute(
        "INSERT INTO assistant_usage_events "
        "(id, session_id, model, input_tokens, cache_read_tokens, cache_write_tokens, "
        "reasoning_tokens, created_at, total_nano_aiu, request_multiplier, "
        "initiator, output_tokens) "
        "VALUES (1, 'sess-1', 'gpt-5.2', 1000, 200, 50, 0, "
        "'2026-08-01T00:05:00Z', NULL, NULL, NULL, NULL)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STORE_DB", str(db_path))

    records, context_records, covered, totals = reader.sync_copilot_session_store(dry_run=True)

    assert len(records) == 1
    attrs = records[0]["attributes"]
    # 1000 (cache-inclusive) - 200 (cache_read) - 50 (cache_write) = 750
    assert attrs["input_tokens"] == "750"
    assert attrs["cache_read_tokens"] == "200"
    assert attrs["cache_creation_tokens"] == "50"
    assert attrs["output_tokens"] == "0"  # not a compaction row
    assert covered == {"sess-1"}
    assert totals[("sess-1", "gpt-5.2")]["input"] == 750
    assert context_records[0]["repo_remote"] == "https://github.com/acme/billing.git"


def test_a_compaction_row_is_the_one_case_that_bills_output_here(tmp_path, monkeypatch):
    db_path = tmp_path / "session-store.db"
    _make_store_db(db_path, with_optional_columns=True)
    conn = sqlite3.connect(str(db_path))
    _insert_session(conn, "sess-1")
    conn.execute(
        "INSERT INTO assistant_usage_events "
        "(id, session_id, model, input_tokens, cache_read_tokens, cache_write_tokens, "
        "reasoning_tokens, created_at, total_nano_aiu, request_multiplier, "
        "initiator, output_tokens) "
        "VALUES (1, 'sess-1', 'gpt-5.2', 100, 0, 0, 0, "
        "'2026-08-01T00:05:00Z', NULL, NULL, 'compaction', 42)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STORE_DB", str(db_path))

    records, _, _, _ = reader.sync_copilot_session_store(dry_run=True)

    assert records[0]["attributes"]["output_tokens"] == "42"


def test_a_non_compaction_row_never_bills_output_here(tmp_path, monkeypatch):
    """Per-turn output is owned by events.jsonl's assistant.message calls;
    billing it here too would double-count."""
    db_path = tmp_path / "session-store.db"
    _make_store_db(db_path, with_optional_columns=True)
    conn = sqlite3.connect(str(db_path))
    _insert_session(conn, "sess-1")
    conn.execute(
        "INSERT INTO assistant_usage_events "
        "(id, session_id, model, input_tokens, cache_read_tokens, cache_write_tokens, "
        "reasoning_tokens, created_at, total_nano_aiu, request_multiplier, "
        "initiator, output_tokens) "
        "VALUES (1, 'sess-1', 'gpt-5.2', 100, 0, 0, 0, "
        "'2026-08-01T00:05:00Z', NULL, NULL, NULL, 999)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STORE_DB", str(db_path))

    records, _, _, _ = reader.sync_copilot_session_store(dry_run=True)

    assert records[0]["attributes"]["output_tokens"] == "0"


def test_the_select_ladder_degrades_on_a_store_with_no_optional_columns(tmp_path, monkeypatch):
    """An older CLI's session-store.db predates `initiator`/`total_nano_aiu`/
    `output_tokens`; the reader must still parse it rather than raising on
    `no such column`."""
    db_path = tmp_path / "session-store.db"
    _make_store_db(db_path, with_optional_columns=False)
    conn = sqlite3.connect(str(db_path))
    _insert_session(conn, "sess-1")
    conn.execute(
        "INSERT INTO assistant_usage_events "
        "(id, session_id, model, input_tokens, cache_read_tokens, cache_write_tokens, "
        "reasoning_tokens, created_at) "
        "VALUES (1, 'sess-1', 'gpt-5.2', 300, 50, 0, 10, '2026-08-01T00:05:00Z')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STORE_DB", str(db_path))

    records, _, covered, _ = reader.sync_copilot_session_store(dry_run=True)

    assert len(records) == 1
    assert records[0]["attributes"]["input_tokens"] == "250"
    assert records[0]["attributes"]["reasoning_tokens"] == "10"
    assert covered == {"sess-1"}


def test_dedup_key_changes_if_the_same_row_id_is_reused_with_different_content(
    tmp_path, monkeypatch
):
    """AUTOINCREMENT restarts if the store is recreated at the same path; the
    content hash in the dedup key stops a genuinely different request under
    a reused id from aliasing onto an old cached key."""
    db_path = tmp_path / "session-store.db"
    _make_store_db(db_path, with_optional_columns=False)
    conn = sqlite3.connect(str(db_path))
    _insert_session(conn, "sess-1")
    conn.execute(
        "INSERT INTO assistant_usage_events "
        "(id, session_id, model, input_tokens, cache_read_tokens, cache_write_tokens, "
        "reasoning_tokens, created_at) "
        "VALUES (1, 'sess-1', 'gpt-5.2', 100, 0, 0, 0, '2026-08-01T00:05:00Z')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STORE_DB", str(db_path))
    first, _, _, _ = reader.sync_copilot_session_store(dry_run=True)

    db_path.unlink()
    _make_store_db(db_path, with_optional_columns=False)
    conn = sqlite3.connect(str(db_path))
    _insert_session(conn, "sess-1")
    conn.execute(
        "INSERT INTO assistant_usage_events "
        "(id, session_id, model, input_tokens, cache_read_tokens, cache_write_tokens, "
        "reasoning_tokens, created_at) "
        "VALUES (1, 'sess-1', 'gpt-5.2', 999, 0, 0, 0, '2026-09-01T00:05:00Z')"
    )
    conn.commit()
    conn.close()
    second, _, _, _ = reader.sync_copilot_session_store(dry_run=True)

    assert first[0]["attributes"]["request_id"] != second[0]["attributes"]["request_id"]
