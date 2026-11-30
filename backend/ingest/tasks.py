"""Mirroring the session timeline into ClickHouse.

Postgres owns the timeline (it is edited by late-arriving hook records);
ClickHouse only needs a copy to ASOF-join against.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import redis
from celery import shared_task
from django.conf import settings
from django.utils import timezone

from analytics.ch import write_client
from ingest.models import Session, SessionInterval

logger = logging.getLogger(__name__)

# Persisted high-water mark for the un-parameterised (production) call: the
# last `SessionInterval.updated_at` this task has successfully mirrored.
# Redis, not Postgres, for the same reason `analytics.guard`'s concurrency
# slot lives there -- it is disposable operational state, not a fact anyone
# reports on, and losing it costs one wide re-scan rather than corrupt data.
_WATERMARK_KEY = "mirror:session_intervals:watermark"
# `blocking_timeout=0`: a run that finds the lock held skips this tick rather
# than queuing up behind it, since another one 60 seconds later will pick up
# whatever this one would have. `timeout` bounds a crashed holder's lock to
# two ticks' worth of staleness rather than wedging the mirror forever.
_LOCK_KEY = "mirror:session_intervals:lock"
_LOCK_TIMEOUT = 120


def _redis() -> redis.Redis:
    return redis.from_url(settings.REDIS_URL)


def _get_watermark(default: datetime) -> datetime:
    raw = _redis().get(_WATERMARK_KEY)
    if not raw:
        return default
    try:
        return datetime.fromisoformat(raw.decode())
    except ValueError:
        logger.warning("Unreadable mirror watermark %r, falling back to default", raw)
        return default


def _set_watermark(value: datetime) -> None:
    _redis().set(_WATERMARK_KEY, value.isoformat())


# ClickHouse `session_interval.valid_to` is not nullable, and the ASOF join only
# reads valid_from, so an open interval is mirrored as far-future rather than as
# a zero timestamp that would read as "closed in 1970".
OPEN_INTERVAL_END = datetime(2106, 1, 1, tzinfo=UTC)

MIRROR_LOOKBACK = timedelta(minutes=15)

# A session whose hook has been silent this long has crashed, been killed, or
# the laptop was closed. Its open interval otherwise bills unbounded time
# through the branch rung's `valid_to is None` path.
STALE_AFTER = timedelta(hours=2)

BATCH = 5_000

COLUMNS = [
    "tenant_id",
    "session_id",
    "seq",
    "repo_key",
    "branch",
    "head_sha",
    "valid_from",
    "valid_to",
    "updated_at",
]


def _rows(queryset, now: datetime) -> list[list]:
    return [
        [
            str(interval.tenant_id),
            interval.session.session_id,
            interval.seq,
            interval.repo_key,
            interval.branch,
            interval.head_sha,
            interval.valid_from,
            interval.valid_to or OPEN_INTERVAL_END,
            now,
        ]
        for interval in queryset
    ]


def _insert(rows: list[list], ch=None, database: str | None = None) -> int:
    if not rows:
        return 0
    # Resolved here, not left as None: `tokenomics` as a literal default once
    # silently coincided with settings.CLICKHOUSE_DATABASE in every tested
    # deployment and stops coinciding in the first one that configures a
    # different name -- see otlp_writer and rollup_pr_daily for the same bug.
    resolved = database or settings.CLICKHOUSE_DATABASE
    ch = ch or write_client(database=resolved)
    for start in range(0, len(rows), BATCH):
        ch.insert(
            "session_interval",
            rows[start : start + BATCH],
            column_names=COLUMNS,
            database=resolved,
        )
    return len(rows)


@shared_task(name="ingest.tasks.mirror_session_intervals")
def mirror_session_intervals(
    minutes: int | None = None,
    ch=None,
    database: str | None = None,
    since: datetime | None = None,
) -> int:
    """Copy recently changed intervals into ClickHouse.

    ReplacingMergeTree keyed on (tenant, session, seq) with `updated_at` as the
    version, so re-sending a row is free and a widened lookback is the recovery
    procedure after a writer outage.

    Keyed on `SessionInterval.updated_at` rather than on the interval's own
    timeline: an offline laptop flushes a spool days after the events
    happened, so its intervals carry days-old `valid_from` values while being
    brand-new rows, and a filter on the interval's own timeline would silently
    never mirror those. `updated_at` (`auto_now`) is fresh exactly when the row
    is fresh, whether "fresh" means just-created or just-closed -- a branch
    switch closes the *previous* interval by setting its `valid_to` long after
    that row was first created (see the field's own docstring), and the old
    "or it's still open" catch-all this replaced re-scanned and re-sent every
    open interval in the system on every single tick to compensate. A
    watermark this task itself advances removes the need for that catch-all
    entirely: nothing is missed, because a close *is* an update.

    `since` bypasses the persisted watermark for a caller that wants a
    specific window (tests; the widened-lookback recovery procedure after a
    writer outage) without disturbing production's own cursor. Passing
    `minutes` does the same, for the same reason it always has. Only the
    argument-free, persisted-watermark path advances that watermark --
    an explicit window is the caller's business, not this task's bookkeeping.

    Wrapped in a lock (`blocking_timeout=0`) so a slow run and the next tick
    60 seconds later cannot interleave their reads of the watermark: two
    concurrent runs each reading the same stale watermark and each advancing
    it afterward is a duplicated-but-harmless re-mirror at best (the target
    table dedups) and a dropped window at worst, if the earlier run's
    `_set_watermark` call executes *after* the later run's and leaves the
    cursor behind where it should be. A run that finds the lock held skips
    entirely and returns 0 rather than queuing -- the next tick covers the
    same ground regardless, so waiting would only delay an identical result.
    """
    lock = _redis().lock(_LOCK_KEY, timeout=_LOCK_TIMEOUT, blocking_timeout=0)
    if not lock.acquire(blocking=False):
        logger.info("Skipping session-interval mirror: a run is already in flight")
        return 0

    try:
        now = timezone.now()
        persist = since is None and minutes is None
        if since is None:
            since = (
                now - timedelta(minutes=minutes)
                if minutes
                else _get_watermark(now - MIRROR_LOOKBACK)
            )

        queryset = (
            SessionInterval.objects.filter(updated_at__gt=since)
            .select_related("session")
            .order_by("pk")
            .iterator(chunk_size=BATCH)
        )
        inserted = _insert(_rows(queryset, now), ch=ch, database=database)
        if persist:
            _set_watermark(now)
        return inserted
    finally:
        try:
            lock.release()
        except redis.exceptions.LockError:
            # Already expired (this run took longer than _LOCK_TIMEOUT) or
            # already released -- either way there is nothing left to free,
            # and raising here would bury whatever exception, if any, is
            # already propagating from the try block above.
            pass


@shared_task(name="ingest.tasks.close_stale_sessions")
def close_stale_sessions(ch=None, database: str | None = None) -> int:
    """Close intervals left open by sessions that stopped reporting.

    Closed at `last_seen_at`, not at now: the time between the last hook record
    and this sweep is time nobody worked, and billing a PR for it would inflate
    exactly the number customers check hardest.
    """
    now = timezone.now()
    cutoff = now - STALE_AFTER

    stale = list(
        SessionInterval.objects.filter(
            valid_to__isnull=True, session__last_seen_at__lt=cutoff
        ).select_related("session")
    )
    if not stale:
        return 0

    for interval in stale:
        interval.valid_to = interval.session.last_seen_at
        # `bulk_update` never touches `auto_now` fields on its own -- only
        # `.save()` does -- so the field has to be set and named explicitly,
        # or a close via this path would be invisible to the mirror's
        # watermark the same way an un-named `update_fields` would be.
        interval.updated_at = now
    SessionInterval.objects.bulk_update(stale, ["valid_to", "updated_at"], batch_size=BATCH)

    sessions = {
        interval.session.pk: interval.session
        for interval in stale
        if interval.session.ended_at is None
    }
    for session in sessions.values():
        session.ended_at = session.last_seen_at
    Session.objects.bulk_update(sessions.values(), ["ended_at"], batch_size=BATCH)

    _insert(_rows(stale, now), ch=ch, database=database)
    logger.info("Closed %d stale session intervals", len(stale))
    return len(stale)
