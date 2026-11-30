"""The guard in front of `periods.close_period`, and the orchestration around it.

`periods.close_period` itself has no opinion about *when* a period is ready --
it will happily sign off a month that still has laptops asleep with unsynced
sessions, because from ClickHouse's point of view those sessions simply do not
exist yet. A close fired on incomplete data locks in an undercount forever
(closing is irreversible by design: `_AppendOnly` refuses update/delete), so
the check here runs first and the close only proceeds once it is satisfied --
or once an operator explicitly overrides it with `force`.

Grace is measured in days, not hours: a developer's laptop can sit asleep over
a weekend and only phone home once it wakes, and the beat schedule itself
retries a refusal daily for a week (`config/celery.py`) rather than trying to
get the exact hour right.

`force` exists for an operator closing a tenant that has gone dark for good
(an offboarded customer, a dead pilot) where nothing will ever arrive to fill
the gap. It is deliberately not a parameter `close_previous_period` (the beat
task) can reach -- only a human running the management command or clicking
the button in Settings can choose to override the guard.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from django.conf import settings
from django.utils import timezone

from attribution import periods
from attribution.models import ClosedPeriod, PeriodClosed
from ingest.models import Session as IngestSession
from ingest.models import SessionInterval
from tenants.models import Tenant


@dataclass(frozen=True)
class CloseCheck:
    """What a close of `period` would look like right now."""

    period: date
    open_intervals: int
    late_sessions: int
    already_closed: bool
    ledger_preview_micros: int


class CloseRefused(RuntimeError):
    """`close()` refused because the guard was not satisfied and `force` was not set."""

    def __init__(self, check: CloseCheck) -> None:
        self.check = check
        super().__init__(
            f"{check.period:%Y-%m} is not ready to close: "
            f"{check.open_intervals} open interval(s), {check.late_sessions} late session(s)"
        )


def previous_period(today: date) -> date:
    """The month before the one `today` falls in.

    `periods.next_period`'s inverse. Months are not a fixed number of days, so
    going backward is computed the same way going forward is: one day before
    this month started is the last day of the one before it.
    """
    return (today.replace(day=1) - timedelta(days=1)).replace(day=1)


def check(
    tenant: Tenant,
    period: date,
    *,
    grace_days: int = 5,
    ch=None,
    database: str | None = None,
) -> CloseCheck:
    """What closing `period` for `tenant` would do, without doing it.

    `open_intervals` and `late_sessions` are read from Postgres (the hook's own
    bookkeeping), not from the ClickHouse mirror -- the mirror lags by up to a
    minute (`mirror-session-intervals`) and the guard exists precisely to catch
    data that has not landed yet, so it must read the freshest source.
    """
    period = period.replace(day=1)
    database = database or settings.CLICKHOUSE_DATABASE
    start, end = periods.period_bounds(period)

    open_intervals = SessionInterval.objects.filter(
        tenant=tenant,
        valid_to__isnull=True,
        valid_from__date__gte=start,
        valid_from__date__lte=end,
    ).count()

    # A session last active near the end of the period, seen only in the last
    # `grace_days` -- the signature of a laptop that was asleep and only just
    # flushed its spool. By the time `grace_days` have passed since the period
    # ended, nothing still inside the period can be "recent" any more, so this
    # naturally clears itself without a second field to track "when did this
    # arrive".
    grace_cutoff = timezone.now() - timedelta(days=grace_days)
    late_sessions = IngestSession.objects.filter(
        tenant=tenant,
        last_seen_at__date__gte=start,
        last_seen_at__date__lte=end,
        last_seen_at__gte=grace_cutoff,
    ).count()

    if ch is None:
        from analytics.ch import write_client

        ch = write_client(database)
    rows = periods.read_snapshot(ch, str(tenant.pk), period, database)

    return CloseCheck(
        period=period,
        open_intervals=open_intervals,
        late_sessions=late_sessions,
        already_closed=periods.is_closed(tenant, period),
        ledger_preview_micros=sum(row.cost_usd_derived_micros for row in rows),
    )


def close(
    tenant: Tenant,
    period: date,
    *,
    force: bool = False,
    grace_days: int | None = None,
    closed_by=None,
    ch=None,
    database: str | None = None,
) -> ClosedPeriod:
    """Close `period`, once the guard is satisfied (or overridden).

    An already-closed period is refused by `periods.close_period` itself
    (`PeriodClosed`, via `ensure_open`) -- that is the append-only layer's own
    immutability guarantee and `force` never reaches it, because there is
    nothing to force: the row already exists and cannot be replaced.
    """
    period = period.replace(day=1)
    if grace_days is None:
        grace_days = settings.ATTRIBUTION_CLOSE_GRACE_DAYS

    result = check(tenant, period, grace_days=grace_days, ch=ch, database=database)
    if not force and (result.open_intervals > 0 or result.late_sessions > 0):
        raise CloseRefused(result)

    return periods.close_period(tenant, period, ch=ch, database=database, closed_by=closed_by)


__all__ = ["CloseCheck", "CloseRefused", "PeriodClosed", "check", "close", "previous_period"]
