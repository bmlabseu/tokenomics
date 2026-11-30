"""Redis Streams buffer between the receiver and the ClickHouse writer.

ClickHouse wants large infrequent inserts; an HTTP request wants to finish in
milliseconds. Not Celery: per-message overhead and result bookkeeping are wrong
for a firehose.
"""

from __future__ import annotations

import json
import logging

import redis.asyncio as aioredis
from django.conf import settings

from common import request_id as request_ctx
from common.metrics import QUEUE_DEPTH

logger = logging.getLogger(__name__)

STREAM_EVENTS = "otlp:events"
STREAM_METRICS = "otlp:metrics"
CONSUMER_GROUP = "writer"

# Rows ClickHouse refused, one entry per rejected row, kept so an operator can
# inspect and replay them. Bounded: a dead-letter stream that itself fills
# Redis is a second outage.
DEAD_LETTER_PREFIX = "otlp:dead:"
DEAD_LETTER_MAXLEN = 100_000


def dead_letter_stream(stream: str) -> str:
    return DEAD_LETTER_PREFIX + stream.removeprefix("otlp:")


_pool: aioredis.Redis | None = None


def client() -> aioredis.Redis:
    global _pool
    if _pool is None:
        _pool = aioredis.from_url(
            settings.REDIS_URL,
            decode_responses=False,
            max_connections=64,
            health_check_interval=30,
        )
    return _pool


class QueueFull(Exception):
    """Raised when the writer has fallen too far behind to accept more."""


async def publish(stream: str, records: list[dict]) -> int:
    """Append one batch. Returns the number of records enqueued.

    The whole export request goes in as a single stream entry. One entry per
    record would multiply Redis overhead by three orders of magnitude for no
    benefit -- the writer wants batches anyway.
    """
    if not records:
        return 0

    redis = client()

    # Backpressure ceiling. If the writer stalls -- ClickHouse down, a bad
    # deploy -- the stream must not consume all of Redis. At this depth the
    # receiver starts returning 503, which the OTLP exporter treats as
    # retryable, so laptops hold their own buffer instead of us losing data
    # silently. Read per call, not cached at import time, so an operator's
    # `override_settings` (or a settings reload) takes effect without a
    # restart.
    max_depth = settings.OTLP_QUEUE_MAX_DEPTH
    depth = await redis.xlen(stream)
    # Set regardless of outcome, including the QueueFull raise below: an
    # operator alerting on this gauge needs to see it climb past the ceiling,
    # not just its value while everything was fine.
    QUEUE_DEPTH.labels(stream=stream).set(depth)
    if depth > max_depth:
        raise QueueFull(f"{stream} depth {depth}")

    entry = {"batch": json.dumps(records, separators=(",", ":")).encode()}
    # Carries the receiver's request id into the writer's log lines, so a
    # skipped or dead-lettered row can be traced back to the export that
    # produced it. Optional: an entry with no `rid` (published outside a
    # request, or before this field existed) still decodes.
    rid = request_ctx.request_id.get()
    if rid:
        entry["rid"] = rid.encode()

    await redis.xadd(
        stream,
        entry,
        # Approximate trimming is dramatically cheaper than exact and the
        # imprecision is irrelevant at this depth.
        maxlen=max_depth,
        approximate=True,
    )
    return len(records)


def ensure_groups_sync(redis_client) -> None:
    """Create the consumer groups using an existing sync client.

    The writer must call this itself: on a fresh Redis the group does not exist
    until the first export lands, so a writer started before any traffic
    crash-loops on NOGROUP.
    """
    import redis as sync_redis

    for stream in (STREAM_EVENTS, STREAM_METRICS):
        try:
            redis_client.xgroup_create(stream, CONSUMER_GROUP, id="0", mkstream=True)
        except sync_redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise


async def ensure_groups() -> None:
    redis = client()
    for stream in (STREAM_EVENTS, STREAM_METRICS):
        try:
            await redis.xgroup_create(stream, CONSUMER_GROUP, id="0", mkstream=True)
        except aioredis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
