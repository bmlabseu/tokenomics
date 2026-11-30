"""Seed the two plans the site sells. Idempotent -- safe to re-run.

DECISION(default): the numbers below are `site/index.html`'s published
figures (EUR 7,99/14,99 per seat/month, 25k pooled agent requests per seat,
EUR 4,99 per additional 100k) per `docs/commercial-model.md`'s open question
1, stored as micros with no separate currency field -- matching the model
shape this build item specifies. `BillingPlan` carries no currency column;
if the founder confirms a currency other than the site's implied EUR, or an
annual price, that is a schema change for a later phase (question 7), not a
value to guess around here.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from billing.models import BillingPlan

# (code, name, seat_price_micros, included_requests_per_seat, overage_price_micros_per_100k)
PLANS = [
    ("solo", "Solo", 7_990_000, 25_000, 4_990_000),
    ("teams", "Teams", 14_990_000, 25_000, 4_990_000),
]


class Command(BaseCommand):
    help = "Create or update the solo/teams BillingPlan rows from the site's published prices."

    def handle(self, *args, **options) -> None:
        for code, name, seat_price, included, overage in PLANS:
            plan, created = BillingPlan.objects.update_or_create(
                code=code,
                defaults={
                    "name": name,
                    "seat_price_micros": seat_price,
                    "included_requests_per_seat": included,
                    "overage_price_micros_per_100k": overage,
                },
            )
            verb = "Created" if created else "Updated"
            self.stdout.write(f"{verb} plan {plan.code!r} ({plan.name}).")
