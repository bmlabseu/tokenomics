"""agent/readers/local_usage.py's Copilot events.jsonl source (5b).

Pins the semantics the plan calls out: `session.shutdown` rollups are
CUMULATIVE across resume legs, so the reader must emit per-leg deltas; a
leg reporting less than its predecessor is a fresh accounting epoch (a
compaction reset), taken at face value rather than clamped to zero; a
session covered by session-store rows never double-bills its rollup, only
the residual beyond what the store's own rows already covered; and a
session is not uploaded until its journal has gone a full day quiet.
"""

from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest

READER_PATH = Path(__file__).resolve().parents[2] / "agent" / "readers" / "local_usage.py"


def _load_reader():
    spec = importlib.util.spec_from_file_location(
        "tokenomics_local_usage_reader_jsonl", READER_PATH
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


def _write_session(
    tmp_path, session_id: str, events: list[dict], *, mtime_offset_seconds: float
) -> Path:
    session_dir = tmp_path / "session-state" / session_id
    session_dir.mkdir(parents=True)
    events_path = session_dir / "events.jsonl"
    events_path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    events_path.stat()
    os_utime_target = time.time() + mtime_offset_seconds
    import os

    os.utime(events_path, (os_utime_target, os_utime_target))
    return events_path


def _shutdown_event(
    model: str,
    *,
    input_tokens: int,
    cache_read=0,
    cache_write=0,
    reasoning=0,
    ts="2026-08-01T00:00:00Z",
):
    return {
        "type": "session.shutdown",
        "timestamp": ts,
        "data": {
            "modelMetrics": {
                model: {
                    "usage": {
                        "inputTokens": input_tokens,
                        "cacheReadTokens": cache_read,
                        "cacheWriteTokens": cache_write,
                        "reasoningTokens": reasoning,
                    }
                }
            }
        },
    }


def test_a_single_leg_rollup_is_emitted_once_quiet(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    _write_session(
        tmp_path,
        "sess-1",
        [_shutdown_event("gpt-5.2", input_tokens=1000, cache_read=100, cache_write=50)],
        mtime_offset_seconds=-25 * 3600,  # 25h old: past the quiet window
    )

    records = reader.sync_copilot_jsonl(dry_run=True, store_covered=set(), store_totals={})

    assert len(records) == 1
    attrs = records[0]["attributes"]
    assert attrs["request_id"] == "copilot:sess-1:shutdown:gpt-5.2:1"
    assert attrs["input_tokens"] == "850"  # 1000 - 100 - 50
    assert attrs["cache_read_tokens"] == "100"


def test_a_session_still_within_the_quiet_window_is_not_uploaded(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    _write_session(
        tmp_path,
        "sess-1",
        [_shutdown_event("gpt-5.2", input_tokens=1000)],
        mtime_offset_seconds=-3600,  # 1h old: still quiet-window-blocked
    )

    records = reader.sync_copilot_jsonl(dry_run=True, store_covered=set(), store_totals={})

    assert records == []


def test_three_resume_legs_yield_per_leg_deltas_not_the_cumulative_total(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    events = [
        _shutdown_event("gpt-5.2", input_tokens=100, ts="2026-08-01T00:00:00Z"),
        _shutdown_event("gpt-5.2", input_tokens=250, ts="2026-08-01T01:00:00Z"),
        # A compaction reset: this leg's cumulative total is LESS than the
        # previous leg's -- taken at face value as a fresh epoch, not
        # clamped to zero.
        _shutdown_event("gpt-5.2", input_tokens=20, ts="2026-08-01T02:00:00Z"),
    ]
    _write_session(tmp_path, "sess-1", events, mtime_offset_seconds=-25 * 3600)

    records = reader.sync_copilot_jsonl(dry_run=True, store_covered=set(), store_totals={})

    by_key = {r["attributes"]["request_id"]: r for r in records}
    assert by_key["copilot:sess-1:shutdown:gpt-5.2:1"]["attributes"]["input_tokens"] == "100"
    assert by_key["copilot:sess-1:shutdown:gpt-5.2:2"]["attributes"]["input_tokens"] == "150"
    assert by_key["copilot:sess-1:shutdown:gpt-5.2:3"]["attributes"]["input_tokens"] == "20"


def test_a_store_covered_session_emits_a_residual_not_the_raw_rollup(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    _write_session(
        tmp_path,
        "sess-1",
        [_shutdown_event("gpt-5.2", input_tokens=1000, cache_read=100)],
        mtime_offset_seconds=-25 * 3600,
    )

    records = reader.sync_copilot_jsonl(
        dry_run=True,
        store_covered={"sess-1"},
        store_totals={
            ("sess-1", "gpt-5.2"): {
                "input": 850,
                "cache_read": 100,
                "cache_write": 0,
                "reasoning": 0,
            }
        },
    )

    request_ids = [r["attributes"]["request_id"] for r in records]
    assert "copilot:sess-1:shutdown:gpt-5.2:1" not in request_ids
    residual = next(
        r
        for r in records
        if r["attributes"]["request_id"] == "copilot:sess-1:shutdown-residual:gpt-5.2:0"
    )
    # cumulative uncached input (1000-100=900) minus what the store already
    # covered (850) = 50 left over.
    assert residual["attributes"]["input_tokens"] == "50"


def test_a_fully_covered_session_emits_no_residual(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    _write_session(
        tmp_path,
        "sess-1",
        [_shutdown_event("gpt-5.2", input_tokens=900, cache_read=0)],
        mtime_offset_seconds=-25 * 3600,
    )

    records = reader.sync_copilot_jsonl(
        dry_run=True,
        store_covered={"sess-1"},
        store_totals={
            ("sess-1", "gpt-5.2"): {"input": 900, "cache_read": 0, "cache_write": 0, "reasoning": 0}
        },
    )

    assert records == []


def test_assistant_message_turns_carry_real_output_tokens_and_provider_from_tool_calls(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    events = [
        {
            "type": "assistant.message",
            "timestamp": "2026-08-01T00:00:00Z",
            "data": {
                "messageId": "msg-1",
                "model": "claude-sonnet-4-5",
                "outputTokens": 42,
                "toolRequests": [{"name": "bash", "toolCallId": "toolu_bdrk_abc"}],
            },
        }
    ]
    _write_session(tmp_path, "sess-1", events, mtime_offset_seconds=-25 * 3600)

    records = reader.sync_copilot_jsonl(dry_run=True, store_covered=set(), store_totals={})

    assert len(records) == 1
    attrs = records[0]["attributes"]
    assert attrs["request_id"] == "copilot:sess-1:msg-1"
    assert attrs["output_tokens"] == "42"
    # toolu_bdrk_ -> bedrock, even though the model name alone would say
    # anthropic -- unpriced-loud rather than mispriced.
    assert attrs["provider"] == "bedrock"


def test_a_resynced_unchanged_file_produces_nothing_new(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "session-state"))
    _write_session(
        tmp_path,
        "sess-1",
        [_shutdown_event("gpt-5.2", input_tokens=100)],
        mtime_offset_seconds=-25 * 3600,
    )

    first = reader.sync_copilot_jsonl(dry_run=False, store_covered=set(), store_totals={})
    second = reader.sync_copilot_jsonl(dry_run=False, store_covered=set(), store_totals={})

    assert len(first) == 1
    assert second == []
