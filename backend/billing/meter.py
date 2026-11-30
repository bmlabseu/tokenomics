"""Rolling and closing the monthly usage meter.

Reads `fact_api_request` directly through `TenantQuery`, per
`docs/commercial-model.md`'s recommended seat definition: a measured seat is
a distinct `developer_id` with at least one attributed request in the
period, excluding the reserved buckets (`attribution.buckets.RESERVED`) and
production-agent rows (a deployed service is not a person, and does not
occupy a seat). An unresolved identity still counts -- see DECISION(default)
below -- so a tenant is never financially rewarded for leaving accounts
unlinked.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta

from django.utils import timezone

from analytics.guard import TenantQuery
from billing.models import BillingMeter

# DECISION(default): docs/commercial-model.md question 4 -- an unresolved
# `developer_id` counts as its own seat. Only the reserved attribution
# buckets and an empty string (never a real person) are excluded here.
_EXCLUDED_DEVELOPER_IDS = ("", "__unallocated__", "__shared__", "__idle__")

# DECISION(default): docs/commercial-model.md question 2 -- a "request" is
# one `fact_api_request` row (one model call), not one agent turn. This is
# what exists today and what DIR-04's agent-subject facts already share, so
# the meter needs no second definition when agent spend is counted for money
# rather than just the pooled-allowance UI.
_METER_SQL = """
SELECT
    uniqExactIf(
        developer_id,
        subject_type != 'agent' AND developer_id NOT IN {excluded:Array(String)}
    ) AS seats,
    count() AS requests
FROM v_fact_billable(tenant_id = {tenant_id:String})
WHERE tenant_id = {tenant_id:String}
  AND ts >= {start:DateTime}
  AND ts < {end:DateTime}
"""


def month_start(moment: date | datetime | None = None) -> date:
    moment = moment or timezone.now().date()
    if isinstance(moment, datetime):
        moment = moment.date()
    return moment.replace(day=1)


def _period_bounds(period: date) -> tuple[date, date]:
    """[start, end) for the calendar month `period` falls in.

    A tiny local helper rather than importing `attribution.periods.period_bounds`:
    the billing app has no reason to depend on the attribution engine's
    lifecycle (the same reasoning `backend/audit/models.py` gives for copying
    `_AppendOnly` instead of importing it).
    """
    start = period.replace(day=1)
    end = (start.replace(day=28) + timedelta(days=7)).replace(day=1)
    return start, end


def measure(tenant_id: str, period: date) -> tuple[int, int, str]:
    """(measured_seats, agent_requests, source_digest) for one tenant-month."""
    start, end = _period_bounds(period)
    rows = TenantQuery(tenant_id).run(
        _METER_SQL,
        {"start": start, "end": end, "excluded": list(_EXCLUDED_DEVELOPER_IDS)},
    )
    row = rows[0] if rows else {}
    seats = row.get("seats") or 0
    requests = row.get("requests") or 0
    digest = hashlib.sha256(f"{tenant_id}|{period:%Y-%m}|{seats}|{requests}".encode()).hexdigest()
    return seats, requests, digest


def roll_meter(tenant, period: date | None = None) -> BillingMeter:
    """Recompute the meter for one tenant's given (default: current) month.

    Refuses to touch a period that has already been closed -- a closed
    meter's numbers are what an invoice was built from, and a later day's
    ClickHouse state (a restatement, a late-arriving session) must not
    silently move them.
    """
    period = month_start(period)
    existing = BillingMeter.objects.filter(tenant=tenant, period=period).first()
    if existing is not None and existing.closed_at is not None:
        raise ValueError(f"{period:%Y-%m} is closed; cannot re-roll")

    seats, requests, digest = measure(str(tenant.pk), period)
    meter, _ = BillingMeter.objects.update_or_create(
        tenant=tenant,
        period=period,
        defaults={
            "measured_seats": seats,
            "agent_requests": requests,
            "source_digest": digest,
        },
    )
    return meter


def close_meter(tenant, period: date) -> BillingMeter:
    """Freeze one month's meter. Refuses while the month is still in progress."""
    period = month_start(period)
    _, period_end = _period_bounds(period)
    if timezone.now().date() < period_end:
        raise ValueError(f"{period:%Y-%m} has not ended yet")

    meter = BillingMeter.objects.get(tenant=tenant, period=period)
    if meter.closed_at is not None:
        raise ValueError(f"{period:%Y-%m} is already closed")

    meter.closed_at = timezone.now()
    meter.save(update_fields=["closed_at"])
    return meter
