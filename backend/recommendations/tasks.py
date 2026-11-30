"""Beat tasks: nightly detection, nightly realized-savings measurement, and
the weekly delivery digest.

`deliver_new_recommendations` imports `notifications.delivery` rather than
recommendations getting its own send path, per the plan this app was built
from: one delivery mechanism (signing, retry, the append-only `Notification`
log) for every kind of outbound message this product sends.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import features
from celery import shared_task
from django.utils import timezone

from analytics.queries import Window
from notifications import delivery
from notifications.models import Notification, NotificationTarget
from recommendations import engine, measure
from recommendations.models import Recommendation
from tenants.models import Tenant

logger = logging.getLogger(__name__)

# How far back each nightly evaluation looks. Fixed rather than "since last
# run" so every detector's estimate is comparable day over day -- a shrinking
# or growing lookback would make `measure.rescale`'s "original window length"
# drift for reasons that have nothing to do with the underlying condition.
EVAL_WINDOW_DAYS = 30

# How far back a "new" recommendation counts as new for the weekly digest.
# Matches the digest's own cadence so a recommendation created on a Tuesday
# is still "new" for the following Monday's send.
DELIVERY_LOOKBACK_DAYS = 7


@shared_task(name="recommendations.tasks.evaluate_recommendations")
def evaluate_recommendations() -> int:
    """Run every detector for every tenant. Core, not gated by a feature flag
    -- the panel itself is open (only delivery is gated), so the data behind
    it has to exist for every tenant regardless of entitlement."""
    end = timezone.now().date()
    start = end - timedelta(days=EVAL_WINDOW_DAYS)
    touched = 0
    for tenant in Tenant.objects.all():
        window = Window(tenant_id=str(tenant.pk), start=start, end=end)
        try:
            touched += engine.evaluate(str(tenant.pk), window)
        except Exception:
            # One tenant's ClickHouse hiccup must not take every other
            # tenant's evaluation down with it -- `task_failure` still fires
            # and pages someone, but the loop keeps going.
            logger.exception("Recommendation evaluation failed for tenant %s", tenant.pk)
    return touched


@shared_task(name="recommendations.tasks.measure_recommendations")
def measure_recommendations() -> int:
    """The realized-savings loop. Tenant-agnostic by construction: `measure`
    already scopes every query through the recommendation's own `tenant_id`,
    same as `evaluate_budgets` does per rule rather than per tenant."""
    return measure.measure()


@shared_task(name="recommendations.tasks.deliver_new_recommendations")
def deliver_new_recommendations() -> int:
    """One weekly email per tenant with an active target and at least one
    recent, non-dismissed recommendation.

    Gated per tenant by `organizations:recommendations` -- the same pattern
    `notifications.tasks.send_weekly_digests` uses for
    `organizations:scheduled-reports`: this only gates the beat *delivery*,
    never the panel itself, which stays open-core (CLAUDE.md's open-core
    boundary is explicit that the attribution/measurement layer must stay
    inspectable without a flag).
    """
    sent = 0
    cutoff = timezone.now() - timedelta(days=DELIVERY_LOOKBACK_DAYS)
    for tenant in Tenant.objects.all():
        if not features.has("organizations:recommendations", tenant):
            continue

        targets = NotificationTarget.objects.filter(
            tenant=tenant, kind=NotificationTarget.Kind.EMAIL, revoked_at__isnull=True
        )
        if not targets.exists():
            continue

        recent = list(
            Recommendation.objects.filter(tenant=tenant, created_at__gte=cutoff).exclude(
                status=Recommendation.Status.DISMISSED
            )
        )
        if not recent:
            continue

        lines = [
            f"- {row.get_kind_display()} ({row.subject_kind}:{row.subject_key or 'org'}): "
            f"${row.estimated_savings_micros / 1_000_000:,.2f} "
            f"{'estimated' if row.basis == Recommendation.Basis.ESTIMATED else 'measured'}"
            for row in recent
        ]
        body = f"{len(recent)} new recommendation(s) for {tenant.name} this week:\n\n" + "\n".join(
            lines
        )
        subject = f"Tokenomics recommendations — {tenant.name}"
        for target in targets:
            delivery.deliver(target, subject, body, kind=Notification.Kind.RECOMMENDATION)
            sent += 1
    return sent
