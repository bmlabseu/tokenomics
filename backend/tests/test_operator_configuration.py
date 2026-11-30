"""Operator-facing OTLP knobs actually do something.

`OTLP_QUEUE_MAX_DEPTH`, `OTLP_MAX_BODY_BYTES` and `OTLP_MAX_DECOMPRESSED_BYTES`
were read from the environment into settings and used by nothing -- the
receiver and queue enforced their own module literals instead. During an
incident the one lever an operator has (raise the shed threshold while the
writer catches up) did nothing, and the setting's presence in the environment
said otherwise. These pin the wiring, not just the ceiling's existence
(`test_otlp_receiver_boundary.py` already does that).
"""

from __future__ import annotations

import importlib

import pytest
import redis as sync_redis
from django.conf import settings
from django.core.management.base import CommandError

from otlp import queue
from otlp import views as otlp_views
from otlp.management.commands.otlp_writer import Command
from tests import test_otlp_receiver_boundary as boundary

_request = boundary._request


def test_the_body_limit_is_the_configured_one(settings):
    """Reloading the module is what proves settings drive the ceiling: a
    monkeypatched module attribute would pass even if the assignment reverted
    to a hardcoded literal, because it would be overwriting that literal
    rather than exercising it.
    """
    original = settings.OTLP_MAX_BODY_BYTES
    settings.OTLP_MAX_BODY_BYTES = 10
    importlib.reload(otlp_views)
    try:
        assert otlp_views._read_body(_request(b"x" * 11, length=None)) is None
        assert otlp_views._read_body(_request(b"x" * 10, length=None)) == b"x" * 10
    finally:
        settings.OTLP_MAX_BODY_BYTES = original
        importlib.reload(otlp_views)


def test_the_decompressed_limit_is_the_configured_one(settings):
    import gzip

    original = settings.OTLP_MAX_DECOMPRESSED_BYTES
    settings.OTLP_MAX_DECOMPRESSED_BYTES = 10
    importlib.reload(otlp_views)
    try:
        payload = b"x" * 11
        compressed = gzip.compress(payload)
        assert otlp_views._read_body(_request(compressed, encoding="gzip")) is None

        at_limit = b"x" * 10
        assert otlp_views._read_body(_request(gzip.compress(at_limit), encoding="gzip")) == at_limit
    finally:
        settings.OTLP_MAX_DECOMPRESSED_BYTES = original
        importlib.reload(otlp_views)


@pytest.mark.asyncio
async def test_the_queue_sheds_at_the_configured_depth(settings, monkeypatch):
    """No real Redis needed: `publish` only calls `xlen` and `xadd`, and the
    depth check happens before either would matter for real."""

    class FakeRedis:
        def __init__(self, depth: int):
            self.depth = depth
            self.xadd_calls: list[dict] = []

        async def xlen(self, stream):
            return self.depth

        async def xadd(self, stream, fields, **kwargs):
            self.xadd_calls.append(kwargs)
            return b"1-1"

    settings.OTLP_QUEUE_MAX_DEPTH = 1

    full = FakeRedis(depth=2)
    monkeypatch.setattr(queue, "client", lambda: full)
    with pytest.raises(queue.QueueFull):
        await queue.publish(queue.STREAM_EVENTS, [{"a": 1}])

    under = FakeRedis(depth=0)
    monkeypatch.setattr(queue, "client", lambda: under)
    assert await queue.publish(queue.STREAM_EVENTS, [{"a": 1}]) == 1
    assert under.xadd_calls == [{"maxlen": 1, "approximate": True}]


# ---------------------------------------------------------------------------
# Writer identity: two processes sharing one consumer name make XAUTOCLAIM
# hand one of them the entries the other is holding mid-batch, and both
# insert them -- silent duplication with no error anywhere. Against a real
# Redis, the way `test_writer_bootstrap.py` tests `ensure_groups_sync`.
# ---------------------------------------------------------------------------


@pytest.fixture
def redis_client():
    conn = sync_redis.from_url(settings.REDIS_URL, decode_responses=False)
    try:
        conn.ping()
    except Exception:  # pragma: no cover - only when Redis is absent
        pytest.skip("Redis unavailable")
    key = Command._identity_key("events", "test-writer")
    conn.delete(key)
    yield conn
    conn.delete(key)


def test_a_second_writer_with_the_same_name_is_refused(redis_client):
    Command._register_identity(redis_client, "events", "test-writer")

    with pytest.raises(CommandError, match="already live"):
        Command._register_identity(redis_client, "events", "test-writer")


def test_registration_is_released_on_shutdown(redis_client):
    key = Command._identity_key("events", "test-writer")
    Command._register_identity(redis_client, "events", "test-writer")
    assert redis_client.get(key) is not None

    Command._release_identity(redis_client, "events", "test-writer")

    assert redis_client.get(key) is None
    # And the name is free again for a fresh writer to claim.
    Command._register_identity(redis_client, "events", "test-writer")
