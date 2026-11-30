"""The one door the private overlay's payment webhook calls through.

Per `docs/commercial-model.md`'s "Payment boundary" section: core owns
measurement and the subscription record, the overlay owns checkout, invoicing
and verifying the payment provider's webhook signature. This function is the
core surface that boundary exposes -- a plain function rather than a Django
signal, because it is easier to test in isolation than a receiver registered
by an optional app, and because core must expose exactly enough surface for
the overlay without knowing the overlay exists: `event` is a plain dict of
already-validated fields, never a raw provider payload, so core carries no
Stripe-shaped (or any other provider's) assumption.
"""

from __future__ import annotations

from datetime import date

from billing.models import BillingPlan, BillingSubscription


class UnknownPlan(ValueError):
    """`event['plan_code']` names no `BillingPlan` row."""


class InvalidSubscriptionEvent(ValueError):
    """`event` is missing a required field or names an unknown status."""


_REQUIRED_FIELDS = ("plan_code", "status", "current_period_start", "current_period_end")


def apply_subscription_event(tenant, event: dict) -> BillingSubscription:
    """Create or update `tenant`'s subscription from a verified provider event.

    `event` keys: `plan_code`, `status` (one of `BillingSubscription.Status`),
    `current_period_start`, `current_period_end` (dates), and optionally
    `trial_ends_at` (datetime), `seat_limit` (int), `external_ref` (str).
    """
    missing = [field for field in _REQUIRED_FIELDS if field not in event]
    if missing:
        raise InvalidSubscriptionEvent(f"missing required field(s): {', '.join(missing)}")

    if event["status"] not in BillingSubscription.Status.values:
        raise InvalidSubscriptionEvent(f"unknown status: {event['status']!r}")

    try:
        plan = BillingPlan.objects.get(code=event["plan_code"])
    except BillingPlan.DoesNotExist:
        raise UnknownPlan(f"no such plan: {event['plan_code']!r}") from None

    period_start: date = event["current_period_start"]
    period_end: date = event["current_period_end"]
    if period_end <= period_start:
        raise InvalidSubscriptionEvent("current_period_end must be after current_period_start")

    subscription, _ = BillingSubscription.objects.update_or_create(
        tenant=tenant,
        defaults={
            "plan": plan,
            "status": event["status"],
            "trial_ends_at": event.get("trial_ends_at"),
            "current_period_start": period_start,
            "current_period_end": period_end,
            "seat_limit": event.get("seat_limit"),
            "external_ref": event.get("external_ref", ""),
        },
    )
    return subscription
