"""A reader sync replayed twice must collapse to one fact row, not two.

Modeled on `test_fact_dedup_clickhouse.py` (which proves the collapse
happens once a row reaches `fact_api_request FINAL`) and
`test_writer_bootstrap.py` (real local Redis, skipped rather than mocked
when unavailable) -- but container-free: no ClickHouse here. What is
provable without ClickHouse is the mechanism `fact_api_request`'s
`ReplacingMergeTree` depends on -- `otlp_writer._stable_event_uid` deriving
the *same* uuid from the *same* `request_id` attribute every time. This
posts the exact JSON body `agent/readers/local_usage.py` would build for one
Cursor bubble, through the real `/v1/logs` receiver, twice -- once as a
first sync, once as a replay of the same bubble (a re-read past a watermark
that was never persisted, or a retried upload) -- and reads the two
resulting stream entries back out to prove they hash to one identity.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
import redis as sync_redis
from asgiref.sync import async_to_sync
from django.conf import settings
from django.test import AsyncClient

from otlp.management.commands.otlp_writer import Command, _stable_event_uid
from otlp.queue import STREAM_EVENTS
from tenants.models import IngestKey

# `/v1/logs` resolves the ingest key on a thread-pool thread that a
# rollback-wrapped transaction's uncommitted rows are invisible to --
# the same reason every agent container test runs transactional.
pytestmark = pytest.mark.django_db(transaction=True)

READER_PATH = Path(__file__).resolve().parents[2] / "agent" / "readers" / "local_usage.py"


def _load_reader():
    spec = importlib.util.spec_from_file_location(
        "tokenomics_local_usage_reader_dedup", READER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reader = _load_reader()


@pytest.fixture
def redis_client():
    conn = sync_redis.from_url(settings.REDIS_URL, decode_responses=False)
    try:
        conn.ping()
    except Exception:  # pragma: no cover - only when Redis is absent
        pytest.skip("Redis unavailable")
    yield conn


@pytest.fixture
def ingest_key(make_tenant):
    tenant = make_tenant(f"reader-dedup-{uuid4().hex[:8]}")
    _, raw = IngestKey.issue(tenant, "local-reader")
    return raw


def _post_logs(raw_key: str, body: bytes) -> int:
    response = async_to_sync(AsyncClient().post)(
        "/v1/logs",
        data=body,
        content_type="application/json",
        headers={"authorization": f"Bearer {raw_key}"},
    )
    return response.status_code


def test_a_replayed_cursor_bubble_hashes_to_one_event_uid(redis_client, ingest_key):
    session_id = f"composer-{uuid4().hex[:8]}"
    dedup_request_id = f"cursor:bubble:bubbleId:{session_id}:uuid-1"
    record = reader.make_log_record(
        event_name="cursor.api_request",
        session_id=session_id,
        model="claude-4.5-sonnet-thinking",
        provider="anthropic",
        request_id=dedup_request_id,
        timestamp=reader.now_epoch(),
        input_tokens=100,
        output_tokens=40,
    )
    body = json.dumps(reader.build_export_request(reader.SCOPE_CURSOR, [record])).encode()

    # Two independent uploads of the *same* bubble -- what a watermark that
    # was never persisted (a crash between read and save) or a retried
    # upload after a 5xx both look like on the wire.
    assert _post_logs(ingest_key, body) == 200
    assert _post_logs(ingest_key, body) == 200

    entries = redis_client.xrevrange(STREAM_EVENTS, count=200)
    matching_batches = []
    for _message_id, fields in entries:
        try:
            decoded = Command._decode_entry(fields)
        except (ValueError, KeyError):
            continue
        for event in decoded:
            if event.get("attributes", {}).get("session.id") == session_id:
                matching_batches.append(event)

    assert len(matching_batches) == 2, "both uploads must reach the stream"
    uids = {_stable_event_uid(event) for event in matching_batches}
    # Same request_id attribute both times -> the same deterministic uuid ->
    # `fact_api_request FINAL` (ReplacingMergeTree, migration 0025) collapses
    # them into exactly one row, the invariant test_fact_dedup_clickhouse.py
    # proves end-to-end against a real ClickHouse.
    assert len(uids) == 1


def test_two_different_bubbles_never_collide(redis_client, ingest_key):
    session_a = f"composer-{uuid4().hex[:8]}"
    session_b = f"composer-{uuid4().hex[:8]}"
    records = [
        reader.make_log_record(
            event_name="cursor.api_request",
            session_id=session_a,
            model="gpt-5.2",
            provider="openai",
            request_id=f"cursor:bubble:bubbleId:{session_a}:uuid-1",
            timestamp=reader.now_epoch(),
            output_tokens=5,
        ),
        reader.make_log_record(
            event_name="cursor.api_request",
            session_id=session_b,
            model="gpt-5.2",
            provider="openai",
            request_id=f"cursor:bubble:bubbleId:{session_b}:uuid-1",
            timestamp=reader.now_epoch(),
            output_tokens=7,
        ),
    ]
    body = json.dumps(reader.build_export_request(reader.SCOPE_CURSOR, records)).encode()

    assert _post_logs(ingest_key, body) == 200

    entries = redis_client.xrevrange(STREAM_EVENTS, count=200)
    matching = []
    for _message_id, fields in entries:
        try:
            decoded = Command._decode_entry(fields)
        except (ValueError, KeyError):
            continue
        for event in decoded:
            if event.get("attributes", {}).get("session.id") in (session_a, session_b):
                matching.append(event)

    assert len(matching) == 2
    uids = {_stable_event_uid(event) for event in matching}
    assert len(uids) == 2
