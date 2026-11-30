"""Beat tasks: the weekly digest and the hourly budget evaluator."""

from __future__ import annotations

import logging

import features
from celery import shared_task

from notifications import budgets, delivery, digest
from notifications.models import NotificationTarget
from tenants.models import Tenant

logger = logging.getLogger(__name__)


@shared_task(name="notifications.tasks.send_weekly_digests")
def send_weekly_digests() -> int:
    """One digest per tenant with at least one active email target.

    Gated per tenant by `organizations:scheduled-reports` -- a tenant that has
    the flag off (or a deployment that has never turned it on for anyone)
    gets no digest at all, rather than one nobody asked for.
    """
    sent = 0
    for tenant in Tenant.objects.all():
        if not features.has("organizations:scheduled-reports", tenant):
            continue
        targets = NotificationTarget.objects.filter(
            tenant=tenant, kind=NotificationTarget.Kind.EMAIL, revoked_at__isnull=True
        )
        if not targets.exists():
            continue
        content = digest.render_digest(tenant)
        for target in targets:
            delivery.deliver(target, content.subject, content.body, kind="digest")
            sent += 1
    return sent


@shared_task(name="notifications.tasks.evaluate_budgets")
def evaluate_budgets() -> int:
    """Fire every budget rule whose current window just crossed its threshold."""
    fired = 0
    for tenant in Tenant.objects.all():
        for rule, spend_micros in budgets.due_rules(tenant):
            body = (
                f"{rule.get_scope_kind_display()} "
                f"{rule.scope_key or tenant.name} has spent "
                f"${spend_micros / 1_000_000:,.2f} this {rule.window}, "
                f"crossing the ${rule.threshold_usd_micros / 1_000_000:,.2f} budget."
            )
            delivery.deliver(
                rule.target,
                f"Tokenomics budget alert — {tenant.name}",
                body,
                kind="budget_alert",
                rule=rule,
            )
            delivery.mark_fired(rule)
            fired += 1
    return fired
