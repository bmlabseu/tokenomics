"""The writer must survive a Redis with no consumer group yet.

`ensure_groups` existed and was called from nowhere, so a writer started before
any export had ever landed crash-looped on NOGROUP. On a fresh install that is
every writer.
"""

from __future__ import annotations

import pytest
import redis as sync_redis
from django.conf import settings

from otlp.queue import CONSUMER_GROUP, STREAM_EVENTS, STREAM_METRICS, ensure_groups_sync


@pytest.fixture
def client():
    conn = sync_redis.from_url(settings.REDIS_URL, decode_responses=False)
    try:
        conn.ping()
    except Exception:  # pragma: no cover - only when Redis is absent
        pytest.skip("Redis unavailable")
    for stream in (STREAM_EVENTS, STREAM_METRICS):
        conn.delete(stream)
    yield conn
    for stream in (STREAM_EVENTS, STREAM_METRICS):
        conn.delete(stream)


def _groups(conn, stream) -> set[str]:
    return {g["name"].decode() for g in conn.xinfo_groups(stream)}


def test_groups_are_created_on_an_empty_redis(client):
    ensure_groups_sync(client)

    for stream in (STREAM_EVENTS, STREAM_METRICS):
        assert CONSUMER_GROUP in _groups(client, stream)


def test_reading_does_not_raise_nogroup_after_bootstrap(client):
    """The exact crash: xreadgroup against a stream with no group."""
    ensure_groups_sync(client)

    assert client.xreadgroup(CONSUMER_GROUP, "test", {STREAM_EVENTS: ">"}, count=1) in ([], None)


def test_bootstrap_is_idempotent(client):
    """Every writer replica runs it at startup; BUSYGROUP must be tolerated."""
    ensure_groups_sync(client)
    ensure_groups_sync(client)

    assert CONSUMER_GROUP in _groups(client, STREAM_EVENTS)


def test_bootstrap_preserves_a_backlog(client):
    """Creating the group must not consume or reset entries already queued."""
    client.xadd(STREAM_EVENTS, {b"batch": b"[]"})
    ensure_groups_sync(client)

    # id="0" means the group starts at the beginning, so a message published
    # before the writer ever ran is still delivered rather than skipped.
    entries = client.xreadgroup(CONSUMER_GROUP, "test", {STREAM_EVENTS: ">"}, count=10)
    assert entries and entries[0][1], "A pre-existing backlog was skipped"


def test_the_writer_command_bootstraps_before_reading():
    """Guards the wiring, not the helper: this is what was missing."""
    import inspect

    from otlp.management.commands.otlp_writer import Command

    source = inspect.getsource(Command.handle)
    assert "ensure_groups_sync" in source, (
        "The writer no longer creates its consumer group, so a fresh install "
        "crash-loops on NOGROUP until the first export arrives."
    )
    assert source.index("ensure_groups_sync") < source.index("xreadgroup"), (
        "The group must be created before the first read"
    )
