"""cc_context.py's spool/flush: a concurrent spool() must never lose a record.

Found against a real vendor, not written speculatively: kimi-cli's hook
engine runs every hook subprocess for one event in parallel
(`asyncio.gather`) rather than sequentially the way every other agent this
hook supports does, and dispatches `PostToolUse` fire-and-forget on top of
that. Wiring `cc_context.py` to more than one Kimi CLI hook event
(`onboarding.agent_configs.kimi_cli_hook_entries`) surfaced a real,
observed-not-theoretical race: `flush()` used to read `spool.jsonl` and then
`unlink()` it, so a `spool()` call landing in that window had its write
silently deleted along with the file the read had already consumed.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "hooks"))
import cc_context as hook


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path)
    monkeypatch.setattr(hook, "SPOOL_PATH", tmp_path / "spool.jsonl")
    return tmp_path


def test_a_spool_call_at_the_exact_toctou_instant_is_not_lost(monkeypatch):
    """The race this file exists to close, reproduced at the narrow window
    that actually mattered: the old code called `SPOOL_PATH.read_text()`
    then `SPOOL_PATH.unlink()` as two separate statements, so a `spool()`
    call landing between them had its write deleted by the `unlink()` along
    with the file the `read_text()` had already consumed. This patches
    `Path.rename` -- the single atomic call the fix replaced that gap with
    -- to fire a concurrent `spool()` at the instant it would have been most
    dangerous under the old code: immediately before the rename.
    """
    monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://example.test")
    monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")

    uploaded: list[dict] = []

    def fake_post(endpoint, token, batch):
        uploaded.extend(batch)
        return True, None

    monkeypatch.setattr(hook, "_post", fake_post)
    hook.spool({"session_id": "s1", "event": "SessionStart"})

    real_rename = Path.rename
    concurrent_spooled = threading.Event()

    def racing_rename(self, target):
        if self == hook.SPOOL_PATH and not concurrent_spooled.is_set():
            concurrent_spooled.set()
            hook.spool({"session_id": "s1", "event": "SessionEnd"})
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", racing_rename)

    hook.flush()

    assert concurrent_spooled.is_set(), "the race was never exercised"
    # Whichever side of the rename the concurrent write landed on, it must
    # end up either uploaded or still sitting in a fresh spool.jsonl -- never
    # neither, which is what the old read-then-unlink code could do.
    remaining = []
    if hook.SPOOL_PATH.exists():
        remaining = [json.loads(line) for line in hook.SPOOL_PATH.read_text().splitlines() if line]
    seen_events = {record["event"] for record in uploaded + remaining}
    assert seen_events == {"SessionStart", "SessionEnd"}, (uploaded, remaining)


def test_flush_uploads_a_spooled_record_and_clears_the_spool(monkeypatch):
    monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://example.test")
    monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")

    sent = []

    def fake_post(endpoint, token, batch):
        sent.extend(batch)
        return True, None

    monkeypatch.setattr(hook, "_post", fake_post)
    hook.spool({"session_id": "s1", "event": "SessionStart"})

    hook.flush()

    assert sent == [{"session_id": "s1", "event": "SessionStart"}]
    assert not hook.SPOOL_PATH.exists()


def test_flush_requeues_on_upload_failure_without_losing_the_record(monkeypatch):
    monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://example.test")
    monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")
    monkeypatch.setattr(hook, "_post", lambda endpoint, token, batch: (False, None))

    hook.spool({"session_id": "s1", "event": "SessionStart"})
    hook.flush()

    remaining = [json.loads(line) for line in hook.SPOOL_PATH.read_text().splitlines() if line]
    assert remaining == [{"session_id": "s1", "event": "SessionStart"}]


def test_flush_no_op_without_endpoint_or_token(monkeypatch):
    """Never spins up a drain file it cannot do anything useful with."""
    monkeypatch.delenv("TOKENOMICS_ENDPOINT", raising=False)
    monkeypatch.delenv("TOKENOMICS_TOKEN", raising=False)
    hook.spool({"session_id": "s1", "event": "SessionStart"})

    hook.flush()

    assert hook.SPOOL_PATH.exists(), "flush() must leave the spool alone with no credentials"


def test_a_stale_flush_lock_is_recovered(monkeypatch, tmp_path):
    """A killed uploader's lock must not wedge every future flush forever."""
    monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://example.test")
    monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")
    sent = []

    def fake_post(endpoint, token, batch):
        sent.append(batch)
        return True, None

    monkeypatch.setattr(hook, "_post", fake_post)

    hook.spool({"session_id": "s1", "event": "SessionStart"})
    lock = tmp_path / "flush.lock"
    lock.touch()
    old = time.time() - 120
    os.utime(lock, (old, old))

    hook.flush()

    assert sent == [[{"session_id": "s1", "event": "SessionStart"}]]
    assert not lock.exists()
