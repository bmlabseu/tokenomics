"""The row builders must emit values clickhouse-connect can actually write.

A float epoch in the ts column type-checks fine, decodes fine, and enqueues
fine. It fails inside the driver's column serialiser at insert time, which
surfaces as a writer crash loop with a traceback pointing at a third-party
file -- nowhere near the row that caused it. And because the entries stay
unacked by design, the writer restarts, re-reads the same batch and dies again
forever, so a single bad column type stops all ingest.

Every column whose ClickHouse type is not a plain string or number gets an
assertion here.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from otlp.management.commands.otlp_writer import (
    EVENT_COLUMNS,
    METRIC_COLUMNS,
    Command,
)

TS_NANO = 1_786_000_000_123_456_789

# What enrich_event fills in. Stubbed because this is about the shape of the row
# handed to the driver, not about pricing or identity resolution.
DERIVED = {
    "tool": "claude_code",
    "tool_version": "1.2.3",
    "developer_id": "d1",
    "tokens_reasoning": 0,
    "billing_unit": "token",
    "billing_qty_micros": 0,
    "context_source": "hook",
    "cost_usd_derived_micros": 4210,
    # Seat-covered usage is split out in SQL, so the mode has to reach the fact.
    "billing_mode": "subscription",
}


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    monkeypatch.setattr(
        "otlp.management.commands.otlp_writer.enrich_event",
        lambda row: row.update(DERIVED),
    )


@pytest.fixture
def event():
    return {
        "tenant_id": "t1",
        "ts_nano": TS_NANO,
        "event_name": "claude_code.api_request",
        "attributes": {"session.id": "s1", "user.email": "dev@example.com"},
        "resource": {"team.id": "core"},
    }


@pytest.fixture
def metric():
    return {
        "tenant_id": "t1",
        "ts_nano": TS_NANO,
        "metric_name": "claude_code.token.usage",
        "value": 1.0,
        "is_delta": True,
        "attributes": {"session.id": "s1"},
        "resource": {},
    }


def test_event_ts_is_a_datetime(event):
    row = dict(zip(EVENT_COLUMNS, Command._event_row(event), strict=True))
    assert isinstance(row["ts"], datetime), f"ts was {type(row['ts']).__name__}"
    assert row["ts"].tzinfo is not None, "A naive datetime is read as server-local time"


def test_metric_ts_is_a_datetime(metric):
    row = dict(zip(METRIC_COLUMNS, Command._metric_row(metric), strict=True))
    assert isinstance(row["ts"], datetime), f"ts was {type(row['ts']).__name__}"
    assert row["ts"].tzinfo is not None


def test_the_timestamp_survives_the_conversion(metric):
    row = dict(zip(METRIC_COLUMNS, Command._metric_row(metric), strict=True))
    # DateTime64(3) keeps milliseconds; anything finer is expected to be lost.
    assert abs(row["ts"].timestamp() - TS_NANO / 1e9) < 0.001


@pytest.mark.parametrize(
    "builder,columns", [("_event_row", EVENT_COLUMNS), ("_metric_row", METRIC_COLUMNS)]
)
def test_row_width_matches_the_column_list(builder, columns, event, metric):
    """A short row inserts silently shifted values rather than failing."""
    source = event if builder == "_event_row" else metric
    assert len(getattr(Command, builder)(source)) == len(columns)


def test_billing_mode_reaches_the_fact_row(event):
    """The seat split happens in SQL, so the mode has to be on the row.

    Without it every rollup would treat subscription usage as metered spend and
    the org total would claim money that no invoice ever charged.
    """
    row = dict(zip(EVENT_COLUMNS, Command._event_row(event), strict=True))
    assert row["billing_mode"] == "subscription"


def test_flush_skips_malformed_rows_without_losing_the_good_ones(event):
    """One bad record must not stall the consumer group forever.

    A crash between ack and insert duplicates a batch; a crash *inside* the row
    builder re-delivers the same bad row on the next claim and dies again, so
    the whole stream wedges. The flush boundary has to drop the bad row and
    carry the good ones.
    """
    inserted = []

    class StubClient:
        def insert(self, table, rows, column_names):
            inserted.extend(rows)

    bad = {**event, "attributes": None}  # .get on None raises inside the builder
    del bad["ts_nano"]  # a missing required column raises inside the builder

    Command._flush(Command(), StubClient(), "events", [event, bad])

    assert len(inserted) == 1, "only the well-formed row may reach ClickHouse"
    assert inserted[0] == Command._event_row(event)


def test_event_uid_is_stable_across_replays(event):
    """A replayed batch must yield the same row identity.

    The writer's ack-after-insert means a crash duplicates a batch; the comment
    promises dedup on request_id but nothing ever implemented it. A
    generateUUIDv4() default made every replay a new id and double-counted the
    request. Deriving the uid from stable fields makes the replay a true
    duplicate that v_request_attributed's GROUP BY request_uid collapses.
    """
    first = Command._event_row(event)
    event["attributes"] = dict(event["attributes"])
    second = Command._event_row(event)
    assert first[EVENT_COLUMNS.index("event_uid")] == second[EVENT_COLUMNS.index("event_uid")]


def test_event_uid_path_prefers_request_id(event):
    """The CLI's own request_id is the strongest identity the vendor gives."""
    event["attributes"]["request_id"] = "req_123"
    a = Command._event_row(event)
    alternate = {**event, "attributes": {**event["attributes"], "user.email": "other@example"}}
    b = Command._event_row(alternate)
    assert a[EVENT_COLUMNS.index("event_uid")] == b[EVENT_COLUMNS.index("event_uid")]
