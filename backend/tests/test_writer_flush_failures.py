"""The writer must tell a ClickHouse outage from a genuine row rejection.

Before this, any insert failure -- ClickHouse down, a restart, a version
upgrade, or one row the server actually refuses -- was treated identically:
three quick attempts and the whole buffer was dropped. Three seconds is
shorter than routine ClickHouse maintenance, and the data being dropped is
telemetry the receiver already answered 200 for. This file pins down the
three behaviours that replace that: an outage backs off without losing
anything, a schema/permissions error stalls loudly rather than bisecting
away every row, and a genuine per-row rejection is bisected out and
dead-lettered so the rest of the batch still lands.
"""

from __future__ import annotations

import json
import time

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError
from django.core.management.base import CommandError

from otlp.management.commands.otlp_writer import (
    EVENT_COLUMNS,
    OUTAGE_BACKOFF_INITIAL_SECONDS,
    OUTAGE_BACKOFF_MAX_SECONDS,
    OUTAGE_GIVE_UP_SECONDS,
    SHUTDOWN_FLUSH_ATTEMPTS,
    STREAM_EVENTS,
    Command,
)
from otlp.queue import DEAD_LETTER_MAXLEN, dead_letter_stream

TS_NANO = 1_786_000_000_123_456_789

# What enrich_event fills in. Stubbed the same way test_writer_row_types.py
# does: this file is about the flush/dead-letter boundary, not pricing.
DERIVED = {
    "tool": "claude_code",
    "tool_version": "1.2.3",
    "developer_id": "d1",
    "tokens_reasoning": 0,
    "billing_unit": "token",
    "billing_qty_micros": 0,
    "context_source": "hook",
    "cost_usd_derived_micros": 4210,
    "billing_mode": "subscription",
}


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    monkeypatch.setattr(
        "otlp.management.commands.otlp_writer.enrich_event",
        lambda row: row.update(DERIVED),
    )


def _event(session_id: str) -> dict:
    return {
        "tenant_id": "t1",
        "ts_nano": TS_NANO,
        "event_name": "claude_code.api_request",
        "attributes": {"session.id": session_id, "user.email": "dev@example.com"},
        "resource": {"team.id": "core"},
    }


class FakeClickHouse:
    """Stands in for clickhouse_connect's client.

    `reject_rows` names session ids that must fail the whole block they
    appear in with a coded DatabaseError, mimicking a server that rejects a
    request containing at least one bad row -- ClickHouse inserts are atomic
    per block, so a batch either lands whole or is refused whole.
    """

    def __init__(self, fail_with: Exception | None = None, reject_rows: tuple[str, ...] = ()):
        self.inserts: list[list[list]] = []
        self.fail_with = fail_with
        self.reject_rows = set(reject_rows)

    def insert(self, table, rows, column_names):
        if self.fail_with is not None:
            raise self.fail_with
        session_idx = column_names.index("session_id")
        if any(row[session_idx] in self.reject_rows for row in rows):
            raise DatabaseError("Type mismatch in column", code=53)
        self.inserts.append(rows)


class FakeRedis:
    """Records xadd calls; xack/xreadgroup are asserted unused where relevant."""

    def __init__(self):
        self.xadds: list[tuple[str, dict, dict]] = []

    def xadd(self, stream, fields, **kwargs):
        self.xadds.append((stream, fields, kwargs))


def test_a_transport_failure_is_an_outage_not_a_dead_letter():
    """A connection refused/timeout is OperationalError with code=None."""
    ch = FakeClickHouse(fail_with=OperationalError("refused"))
    redis_client = FakeRedis()

    with pytest.raises(OperationalError):
        Command()._flush(ch, "events", [_event("s1")], redis_client)

    assert redis_client.xadds == []


def test_a_memory_limit_rejection_is_treated_as_transient():
    """MEMORY_LIMIT_EXCEEDED (241) clears on its own; it is not this data's fault."""
    ch = FakeClickHouse(fail_with=DatabaseError("memory limit exceeded", code=241))
    redis_client = FakeRedis()

    with pytest.raises(DatabaseError):
        Command()._flush(ch, "events", [_event("s1")], redis_client)

    assert redis_client.xadds == []


def test_a_schema_error_stalls_rather_than_dropping():
    """UNKNOWN_TABLE (60) affects every row; bisecting would dead-letter all of them."""
    ch = FakeClickHouse(fail_with=DatabaseError("unknown table", code=60))
    redis_client = FakeRedis()

    with pytest.raises(DatabaseError):
        Command()._flush(ch, "events", [_event("s1")], redis_client)

    assert redis_client.xadds == []


def test_a_bad_row_is_bisected_out_and_the_rest_land():
    ch = FakeClickHouse(reject_rows=("bad",))
    redis_client = FakeRedis()
    rows = [_event(f"good{i}") for i in range(7)] + [_event("bad")]

    inserted, dead = Command()._flush(ch, "events", rows, redis_client)

    assert (inserted, dead) == (7, 1)
    assert len(redis_client.xadds) == 1
    stream, fields, _ = redis_client.xadds[0]
    assert stream == dead_letter_stream(STREAM_EVENTS)
    dead_row = json.loads(fields["row"])
    assert dead_row["attributes"]["session.id"] == "bad"

    session_idx = EVENT_COLUMNS.index("session_id")
    landed_sessions = {row[session_idx] for batch in ch.inserts for row in batch}
    assert landed_sessions == {f"good{i}" for i in range(7)}


def test_dead_letter_entries_carry_the_error_and_are_bounded():
    ch = FakeClickHouse(reject_rows=("bad",))
    redis_client = FakeRedis()

    Command()._flush(ch, "events", [_event("bad")], redis_client)

    assert len(redis_client.xadds) == 1
    _, fields, kwargs = redis_client.xadds[0]
    assert kwargs == {"maxlen": DEAD_LETTER_MAXLEN, "approximate": True}
    assert b"Type mismatch" in fields["error"] or "Type mismatch" in fields["error"]


def test_backoff_doubles_and_caps(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    clock = {"t": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    command = Command()
    outage_since = None
    backoff = OUTAGE_BACKOFF_INITIAL_SECONDS
    for _ in range(7):
        outage_since, backoff = command._handle_flush_failure(
            OperationalError("refused"), outage_since, backoff
        )

    assert sleeps == [1, 2, 4, 8, 16, 30, 30]
    assert backoff == OUTAGE_BACKOFF_MAX_SECONDS


def test_the_writer_gives_up_after_the_ceiling_with_entries_unacked(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    clock = {"t": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])

    command = Command()
    outage_since, backoff = command._handle_flush_failure(
        OperationalError("refused"), None, OUTAGE_BACKOFF_INITIAL_SECONDS
    )
    clock["t"] = OUTAGE_GIVE_UP_SECONDS + 1

    with pytest.raises(CommandError):
        command._handle_flush_failure(OperationalError("refused"), outage_since, backoff)


def test_no_new_entries_are_read_while_an_outage_is_open(monkeypatch):
    """Drives the real `handle()` loop with faked Redis/ClickHouse clients.

    The first pass reads one entry and its flush fails, opening an outage; the
    second pass must not call `xreadgroup` again -- taking on more entries
    while the buffer in hand cannot land only grows the eventual backlog.
    """
    monkeypatch.setattr(
        "otlp.management.commands.otlp_writer.ensure_groups_sync", lambda client: None
    )
    monkeypatch.setattr(
        "otlp.management.commands.otlp_writer.clickhouse_connect.get_client",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr("otlp.management.commands.otlp_writer.time.sleep", lambda s: None)

    # A clock that advances on every call so `expired` trips on the very
    # first iteration -- a frozen clock would make the buffer grow to
    # TARGET_ROWS before a flush is ever attempted, which defeats the point
    # of this test. The step is tiny relative to OUTAGE_GIVE_UP_SECONDS
    # (1800s) so it never trips the give-up ceiling either.
    clock = {"t": 10_000.0}

    def fake_monotonic():
        clock["t"] += 2.0
        return clock["t"]

    monkeypatch.setattr("otlp.management.commands.otlp_writer.time.monotonic", fake_monotonic)

    command = Command()
    read_calls = []
    batch = json.dumps([_event("s1")], separators=(",", ":")).encode()

    class FakeSyncRedis:
        def xautoclaim(self, *args, **kwargs):
            return b"0-0", [], None

        def xpending(self, *args, **kwargs):
            # `_reclaim` samples this every call now (tokenomics_writer_pending_entries);
            # this test only cares about the outage/read-suppression behaviour.
            return {"pending": 0}

        def xreadgroup(self, *args, **kwargs):
            read_calls.append(1)
            return [(STREAM_EVENTS.encode(), [(b"1-1", {b"batch": batch})])]

        def xack(self, *args, **kwargs):
            raise AssertionError("must not ack while the outage is open")

        # The writer identity registration this test drives through `handle()`
        # needs a real-enough SET/EXPIRE/DELETE; nothing here asserts on them.
        def set(self, *args, **kwargs):
            return True

        def expire(self, *args, **kwargs):
            return True

        def delete(self, *args, **kwargs):
            return 1

    fake_redis = FakeSyncRedis()
    monkeypatch.setattr(
        "otlp.management.commands.otlp_writer.redis.from_url", lambda *a, **k: fake_redis
    )

    flush_calls = {"n": 0}

    def failing_flush(self, ch, kind, rows, redis_client=None):
        flush_calls["n"] += 1
        if flush_calls["n"] >= 2:
            command.running = False
        raise OperationalError("refused")

    monkeypatch.setattr(Command, "_flush", failing_flush)

    command.handle(stream="events", consumer="c1")

    assert len(read_calls) == 1, "xreadgroup must not be called again once the outage is open"


def test_shutdown_flush_retries_then_leaves_entries_unacked(monkeypatch, caplog):
    monkeypatch.setattr("otlp.management.commands.otlp_writer.time.sleep", lambda s: None)

    attempts = {"n": 0}

    def failing_flush(self, ch, kind, rows, redis_client=None):
        attempts["n"] += 1
        raise OperationalError("refused")

    monkeypatch.setattr(Command, "_flush", failing_flush)

    class FakeRedisAck:
        def xack(self, *args, **kwargs):
            raise AssertionError("unacked entries must stay unacked when the flush never lands")

    command = Command()
    with caplog.at_level("ERROR", logger="otlp.management.commands.otlp_writer"):
        command._flush_at_shutdown(
            object(), FakeRedisAck(), STREAM_EVENTS, "events", [_event("s1")], [b"1-1"]
        )

    assert attempts["n"] == SHUTDOWN_FLUSH_ATTEMPTS
    assert any("unacked" in record.message for record in caplog.records)
