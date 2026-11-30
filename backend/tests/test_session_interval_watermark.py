"""The session-interval mirror's watermark and overlap lock.

`ingest.tasks.mirror_session_intervals` used to re-scan every still-open
interval in the system on every 60-second tick, and had a latent gap besides:
an interval closed long after it was created (a branch switch, hours into a
session) fell outside both the "recently created" window and the "still
open" catch-all the moment it closed, and never reached ClickHouse with its
real `valid_to`. A high-water mark on `SessionInterval.updated_at` fixes both
-- see the field's own docstring -- and this file is the correctness net for
it, against a real ClickHouse the way `test_analytics_mirrors.py` already
proves the rest of this mirror.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import redis
from django.conf import settings
from django.utils import timezone

from ingest import tasks as ingest_tasks
from ingest.models import Session, SessionInterval
from ingest.tasks import mirror_session_intervals
from tenants.models import Tenant
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

REPO = harness.REPO

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch


@pytest.fixture(autouse=True)
def _clean_redis_state():
    """This task's watermark and lock are process-wide Redis keys, so a run
    left over from another test (or a previous invocation of this same test)
    would make the very thing under test -- "does the watermark start from
    the right place" -- depend on unrelated history. Every test in this file
    starts from a genuinely empty cursor."""
    client = redis.from_url(settings.REDIS_URL)
    client.delete(ingest_tasks._WATERMARK_KEY, ingest_tasks._LOCK_KEY)
    yield
    client.delete(ingest_tasks._WATERMARK_KEY, ingest_tasks._LOCK_KEY)


@pytest.fixture
def now():
    return timezone.now()


@pytest.fixture
def session(now):
    tenant = Tenant.objects.create(slug=f"t{now.timestamp():.0f}", name="Acme")
    return Session.objects.create(
        tenant=tenant,
        session_id="sess-1",
        started_at=now - timedelta(hours=2),
        last_seen_at=now,
    )


def _mirrored_branch(ch, tenant_id: str) -> list[str]:
    rows = ch.rows(
        f"SELECT branch, valid_to FROM {ch.database}.session_interval FINAL "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} ORDER BY seq",
        tenant_id=tenant_id,
    )
    return rows


def test_a_run_that_finds_the_lock_held_skips_and_returns_zero(ch, session, now):
    SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="main",
        valid_from=now - timedelta(hours=1),
        valid_to=None,
    )

    held = redis.from_url(settings.REDIS_URL).lock(ingest_tasks._LOCK_KEY, timeout=60)
    assert held.acquire(blocking=False)
    try:
        assert mirror_session_intervals(ch=ch.client, database=ch.database) == 0
    finally:
        held.release()

    # The lock is free again, so the same call now proceeds normally.
    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 1


def test_a_late_edit_is_still_mirrored(ch, session, now):
    """The gap the old design had: an interval closed long after creation
    must still reach ClickHouse with its real valid_to, not stay mirrored as
    open forever."""
    interval = SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="feature/a",
        valid_from=now - timedelta(hours=3),
        valid_to=None,
    )

    # First pass: the interval is open, and lands that way.
    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 1
    first = _mirrored_branch(ch, str(session.tenant_id))
    assert first[0]["valid_to"].year == ingest_tasks.OPEN_INTERVAL_END.year

    # A branch switch closes it, long after the watermark advanced past its
    # creation. `save(update_fields=[...])` includes "updated_at" precisely so
    # this is visible to the mirror -- see ingest/views.py's write path.
    close_ts = now - timedelta(minutes=5)
    interval.valid_to = close_ts
    interval.save(update_fields=["valid_to", "updated_at"])

    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 1
    second = _mirrored_branch(ch, str(session.tenant_id))
    assert second[0]["valid_to"].replace(microsecond=0) == close_ts.replace(
        microsecond=0, tzinfo=None
    )


def test_an_interval_untouched_since_the_last_run_is_not_re_sent(ch, session, now):
    """The point of the watermark: a still-open interval that nothing has
    changed does not need mirroring on every tick -- its ClickHouse copy
    already says everything true about it."""
    SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="main",
        valid_from=now - timedelta(hours=1),
        valid_to=None,
    )

    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 1
    # Nothing changed between these two calls.
    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 0


def test_an_explicit_since_bypasses_and_does_not_move_the_persisted_watermark(ch, session, now):
    """`since` (and `minutes`) are for a caller with its own window in mind --
    a test, or a widened-lookback recovery run -- and must not perturb the
    cursor the production, argument-free call relies on."""
    SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="main",
        valid_from=now - timedelta(hours=1),
        valid_to=None,
    )

    assert (
        mirror_session_intervals(ch=ch.client, database=ch.database, since=now - timedelta(days=1))
        == 1
    )
    # The persisted watermark was never touched by the call above, so the
    # production path still sees this interval as unmirrored.
    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 1
