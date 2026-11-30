"""agent/readers/local_usage.py's Cursor source (stage 5a).

No Django, no database: the reader is a standalone stdlib script imported by
path, the same way test_repo_scoping.py loads `cc_context.py`. These pin the
semantics ported from CodeBurn's `src/providers/cursor.ts` the plan calls
out specifically: bubble dedup by the raw SQLite key (not by token counts,
which mutate in place while Cursor streams), the v3 zero-token char
estimate with its `tokenomics.tokens_estimated` flag, the agentKv fallback with
`tokenomics.ts_source="file_mtime"`, and watermark-bounded re-reads.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path

import pytest

READER_PATH = Path(__file__).resolve().parents[2] / "agent" / "readers" / "local_usage.py"


def _load_reader():
    spec = importlib.util.spec_from_file_location("tokenomics_local_usage_reader", READER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reader = _load_reader()


def _make_cursor_db(path: Path, bubbles: list[dict], agentkv: list[dict] | None = None) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
    for bubble in bubbles:
        conn.execute(
            "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
            (bubble["key"], json.dumps(bubble["value"])),
        )
    for row in agentkv or []:
        conn.execute(
            "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
            (row["key"], json.dumps(row["value"])),
        )
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(reader, "SPOOL_PATH", tmp_path / "state" / "reader-spool.jsonl")
    monkeypatch.setattr(reader, "WATERMARKS_DIR", tmp_path / "state" / "readers")
    # Never touch this machine's real VS Code profile from a test.
    monkeypatch.setenv("TOKENOMICS_COPILOT_VSCODE_HOME", str(tmp_path / "no-such-vscode-home"))
    yield


def test_a_real_token_bubble_becomes_one_record(tmp_path, monkeypatch):
    db_path = tmp_path / "state.vscdb"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    _make_cursor_db(
        db_path,
        bubbles=[
            {
                "key": "bubbleId:composer-1:uuid-1",
                "value": {
                    "type": 2,
                    "tokenCount": {"inputTokens": 100, "outputTokens": 40},
                    "modelInfo": {"modelName": "claude-4.5-sonnet-thinking"},
                    "createdAt": now_iso,
                    "requestId": "req-1",
                    "text": "hello",
                },
            }
        ],
    )
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(db_path))

    records = reader.sync_cursor(dry_run=True)

    assert len(records) == 1
    record = records[0]
    assert record["event_name"] == "cursor.api_request"
    assert record["attributes"]["input_tokens"] == "100"
    assert record["attributes"]["output_tokens"] == "40"
    assert record["attributes"]["model"] == "claude-4.5-sonnet-thinking"
    assert record["attributes"]["provider"] == "anthropic"
    assert record["attributes"]["request_id"] == "cursor:bubble:bubbleId:composer-1:uuid-1"
    assert "tokenomics.tokens_estimated" not in record["attributes"]


def test_a_v3_zero_token_bubble_is_char_estimated_and_flagged(tmp_path, monkeypatch):
    db_path = tmp_path / "state.vscdb"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    reply_text = "x" * 40  # 40 chars / 4 per token = 10 tokens
    _make_cursor_db(
        db_path,
        bubbles=[
            {
                "key": "bubbleId:composer-2:uuid-1",
                "value": {
                    "type": 2,  # assistant reply
                    "tokenCount": {"inputTokens": 0, "outputTokens": 0},
                    "modelInfo": {"modelName": "gpt-5.2"},
                    "createdAt": now_iso,
                    "text": reply_text,
                },
            }
        ],
    )
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(db_path))

    records = reader.sync_cursor(dry_run=True)

    assert len(records) == 1
    attrs = records[0]["attributes"]
    assert attrs["output_tokens"] == "10"
    assert attrs["input_tokens"] == "0"
    assert attrs["tokenomics.tokens_estimated"] == "true"
    # The reply text itself must never leave the process.
    assert reply_text not in json.dumps(records)


def test_agentkv_fallback_is_only_used_when_no_bubble_covers_the_request(tmp_path, monkeypatch):
    db_path = tmp_path / "state.vscdb"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    _make_cursor_db(
        db_path,
        bubbles=[
            {
                "key": "bubbleId:composer-3:uuid-1",
                "value": {
                    "type": 2,
                    "tokenCount": {"inputTokens": 5, "outputTokens": 5},
                    "createdAt": now_iso,
                    "requestId": "req-covered",
                },
            }
        ],
        agentkv=[
            # Covered by a bubble above -> must NOT also emit an agentKv row.
            {
                "key": "agentKv:blob:1",
                "value": {
                    "role": "user",
                    "content": "covered prompt text",
                    "providerOptions": {
                        "cursor": {"requestId": "req-covered", "modelName": "gpt-5"}
                    },
                },
            },
            # Not covered by any bubble -> the fallback path.
            {
                "key": "agentKv:blob:2",
                "value": {
                    "role": "user",
                    "content": "x" * 20,
                    "providerOptions": {
                        "cursor": {"requestId": "req-orphan", "modelName": "gpt-5"}
                    },
                },
            },
            {
                "key": "agentKv:blob:3",
                "value": {
                    "role": "assistant",
                    "content": json.dumps([{"type": "text", "text": "y" * 12}]),
                    "providerOptions": {},
                },
            },
        ],
    )
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(db_path))

    records = reader.sync_cursor(dry_run=True)

    orphan = [r for r in records if r["attributes"]["session.id"] == "req-orphan"]
    covered = [r for r in records if r["attributes"]["request_id"] == "cursor:agentKv:req-covered"]
    assert covered == []
    assert len(orphan) == 1
    attrs = orphan[0]["attributes"]
    assert attrs["request_id"] == "cursor:agentKv:req-orphan"
    assert attrs["tokenomics.ts_source"] == "file_mtime"
    assert attrs["tokenomics.tokens_estimated"] == "true"


def test_a_resync_with_no_new_rows_produces_nothing_new(tmp_path, monkeypatch):
    db_path = tmp_path / "state.vscdb"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    _make_cursor_db(
        db_path,
        bubbles=[
            {
                "key": "bubbleId:composer-1:uuid-1",
                "value": {
                    "type": 2,
                    "tokenCount": {"inputTokens": 10, "outputTokens": 10},
                    "createdAt": now_iso,
                },
            }
        ],
    )
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(db_path))

    first = reader.sync_cursor(dry_run=False)
    second = reader.sync_cursor(dry_run=False)

    assert len(first) == 1
    assert second == []


def test_streaming_token_updates_do_not_double_count(tmp_path, monkeypatch):
    """Cursor mutates a bubble's token counts in place while streaming
    completes; the dedup key is the stable SQLite row key, never the
    (mutable) token counts -- the exact regression CodeBurn's own
    `cursor-bubble-dedup.test.ts` pins."""
    db_path = tmp_path / "state.vscdb"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    _make_cursor_db(
        db_path,
        bubbles=[
            {
                "key": "bubbleId:composer-1:uuid-1",
                "value": {
                    "type": 2,
                    "tokenCount": {"inputTokens": 1, "outputTokens": 1},
                    "createdAt": now_iso,
                },
            }
        ],
    )
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(db_path))
    first = reader.sync_cursor(dry_run=False)
    assert len(first) == 1

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE cursorDiskKV SET value = ? WHERE key = ?",
        (
            json.dumps(
                {
                    "type": 2,
                    "tokenCount": {"inputTokens": 500, "outputTokens": 500},
                    "createdAt": now_iso,
                }
            ),
            "bubbleId:composer-1:uuid-1",
        ),
    )
    conn.commit()
    conn.close()

    second = reader.sync_cursor(dry_run=False)
    assert second == []  # ROWID watermark already passed this row


def test_status_exits_cleanly_with_no_cursor_db(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(tmp_path / "does-not-exist.vscdb"))
    reader.print_status()
    out = capsys.readouterr().out
    assert "cursor" in out
