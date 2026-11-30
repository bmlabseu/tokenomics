"""agent/readers/local_usage.py's JetBrains Copilot source (5c, opt-in).

The JetBrains plugin's Nitrite (H2 MVStore) `.db` has no token accounting at
all -- these fixtures exercise the latin-1 byte scan CodeBurn's own approach
(pure string scan, no deserializer, no dependency) is ported from: an
AgentRound reply for agent/plan mode, a Markdown `text` for ask mode, an
empty AgentRound reply billed nothing (never falls back to the user's own
prompt), and the per-conversation turn-index dedup key.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

READER_PATH = Path(__file__).resolve().parents[2] / "agent" / "readers" / "local_usage.py"


def _load_reader():
    spec = importlib.util.spec_from_file_location("tokenomics_local_usage_reader_jb", READER_PATH)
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


def _write_nitrite_db(path: Path, blob: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob.encode("latin-1"))


def _agent_round_blob(reply: str, *, model: str = "claude-opus-4.5") -> str:
    escaped_reply = reply.replace('"', '\\"')
    return (
        '{"__first__":{"type":"Subgraph","model":"'
        + model
        + '","records":{"r1":{"type":"AgentRound",'
        '"data":"{\\"roundId\\":1,\\"reply\\":\\"' + escaped_reply + '\\"}"}}}}'
    )


def _markdown_blob(text: str) -> str:
    escaped_text = text.replace('"', '\\"')
    return (
        '{"__first__":{"type":"Subgraph","records":{"r1":{"type":"Markdown",'
        '"data":"{\\"text\\":\\"' + escaped_text + '\\"}"}}}}'
    )


def _store_dir(root: Path, *, ide="iu", kind="chat-agent-sessions", store_id="store-1") -> Path:
    return root / ide / kind / store_id


def test_agent_mode_reply_is_char_estimated_and_flagged(tmp_path, monkeypatch):
    root = tmp_path / "github-copilot"
    monkeypatch.setenv("TOKENOMICS_COPILOT_JETBRAINS_DIR", str(root))
    reply = "x" * 40  # 10 tokens
    _write_nitrite_db(
        _store_dir(root) / "copilot-1-nitrite.db",
        _agent_round_blob(reply),
    )

    records = reader.sync_copilot_jetbrains(dry_run=True)

    assert len(records) == 1
    attrs = records[0]["attributes"]
    assert attrs["output_tokens"] == "10"
    assert attrs["input_tokens"] == "0"
    assert attrs["tokenomics.tokens_estimated"] == "true"
    assert attrs["tokenomics.ts_source"] == "file_mtime"
    assert attrs["request_id"] == "copilot:jb:store-1:0"
    assert attrs["model"] == "claude-opus-4-5"  # dots on disk, dashes in the price book
    assert reply not in str(records)  # the reply text itself never leaves the process


def test_ask_mode_uses_the_markdown_text():
    reply = "y" * 20  # 5 tokens
    blob = _markdown_blob(reply)
    text = reader._extract_jetbrains_response_text(blob)
    assert text == reply


def test_an_empty_agent_round_reply_is_billed_nothing_not_the_users_prompt(tmp_path, monkeypatch):
    """In agent mode the Markdown record holds the USER's prompt, not the
    reply -- an empty AgentRound reply (a failed turn, a pure tool-call
    round) must never fall back to it."""
    root = tmp_path / "github-copilot"
    monkeypatch.setenv("TOKENOMICS_COPILOT_JETBRAINS_DIR", str(root))
    _write_nitrite_db(_store_dir(root) / "copilot-1-nitrite.db", _agent_round_blob(""))

    records = reader.sync_copilot_jetbrains(dry_run=True)

    assert records == []


def test_multiple_turns_in_one_store_get_sequential_turn_indices(tmp_path, monkeypatch):
    root = tmp_path / "github-copilot"
    monkeypatch.setenv("TOKENOMICS_COPILOT_JETBRAINS_DIR", str(root))
    # Deliberately different lengths (20 vs. 60 chars -> 5 vs. 15 tokens) so a
    # window that bled past its own turn into the next one's reply would be
    # visible as an inflated token count, not just a missing/duplicate key.
    blob = _agent_round_blob("a" * 20) + _agent_round_blob("b" * 60)
    _write_nitrite_db(_store_dir(root) / "copilot-1-nitrite.db", blob)

    records = reader.sync_copilot_jetbrains(dry_run=True)

    by_key = {r["attributes"]["request_id"]: r for r in records}
    assert set(by_key) == {"copilot:jb:store-1:0", "copilot:jb:store-1:1"}
    assert by_key["copilot:jb:store-1:0"]["attributes"]["output_tokens"] == "5"
    assert by_key["copilot:jb:store-1:1"]["attributes"]["output_tokens"] == "15"


def test_no_model_token_falls_back_to_the_unpriced_loud_bucket(tmp_path, monkeypatch):
    root = tmp_path / "github-copilot"
    monkeypatch.setenv("TOKENOMICS_COPILOT_JETBRAINS_DIR", str(root))
    blob = _agent_round_blob("z" * 20, model="some-unknown-thing")
    _write_nitrite_db(_store_dir(root) / "copilot-1-nitrite.db", blob)

    records = reader.sync_copilot_jetbrains(dry_run=True)

    assert records[0]["attributes"]["model"] == "copilot-jetbrains"


def test_jetbrains_is_opt_in_and_skipped_by_default(tmp_path, monkeypatch):
    root = tmp_path / "github-copilot"
    monkeypatch.setenv("TOKENOMICS_COPILOT_JETBRAINS_DIR", str(root))
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(tmp_path / "no-such-cursor-db.vscdb"))
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STORE_DB", str(tmp_path / "no-such-store.db"))
    monkeypatch.setenv(
        "TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "no-such-session-state")
    )
    monkeypatch.setenv("TOKENOMICS_COPILOT_OTEL_DB", str(tmp_path / "no-such-otel.db"))
    # Isolates chatSessions/transcripts discovery from this machine's real
    # VS Code profile -- otherwise run_sync would scan whatever the developer
    # running the test suite actually has installed.
    monkeypatch.setenv("TOKENOMICS_COPILOT_VSCODE_HOME", str(tmp_path / "no-such-vscode-home"))
    _write_nitrite_db(_store_dir(root) / "copilot-1-nitrite.db", _agent_round_blob("q" * 20))

    without_flag = reader.run_sync(dry_run=True, jetbrains=False)
    with_flag = reader.run_sync(dry_run=True, jetbrains=True)

    assert without_flag["copilot_jetbrains"] == 0
    assert with_flag["copilot_jetbrains"] == 1
