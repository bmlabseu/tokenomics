"""Beat tasks: roll the current month's meter daily, close the previous one."""

from __future__ import annotations

import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from billing import meter
from billing.models import BillingMeter

logger = logging.getLogger(__name__)


@shared_task(name="billing.tasks.roll_meters")
def roll_meters() -> int:
    """Recompute this month's meter for every subscribed tenant.

    Only tenants with a `BillingSubscription` are touched -- a self-hosted
    deployment that never installs a payment overlay has no subscriptions at
    all, and should not pay for a ClickHouse scan nobody will ever read.
    """
    from tenants.models import Tenant

    rolled = 0
    for tenant in Tenant.objects.filter(billing_subscription__isnull=False):
        try:
            meter.roll_meter(tenant)
            rolled += 1
        except ValueError:
            # Already closed for this period -- a late-running task after
            # the close job, not an error worth failing the beat run over.
            continue
    return rolled


@shared_task(name="billing.tasks.close_previous_billing_period")
def close_previous_billing_period() -> int:
    """Close last month's meter for every subscribed tenant, once.

    Mirrors `attribution.tasks.close_previous_period`'s idempotence: a tenant
    whose previous month is already closed, or who has no meter row for it
    yet (never billed, or `roll_meters` has not run since), is skipped
    rather than failing the whole run.
    """
    from tenants.models import Tenant

    today = timezone.now().date()
    previous_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)

    closed = 0
    for tenant in Tenant.objects.filter(billing_subscription__isnull=False):
        try:
            row = BillingMeter.objects.get(tenant=tenant, period=previous_month)
        except BillingMeter.DoesNotExist:
            continue
        if row.closed_at is not None:
            continue
        try:
            meter.close_meter(tenant, previous_month)
            closed += 1
        except ValueError:
            continue
    return closed
