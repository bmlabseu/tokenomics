"""Plans, subscriptions and the append-only-once-closed usage meter.

Named with a `Billing` prefix throughout -- `docs/commercial-model.md`'s own
recommendation, so `grep -rn Billing` or an editor's fuzzy file search never
returns `tenants.DeveloperPlan` or `pricing.SeatPrice` results by accident.
Those two model *vendor* billing (what a developer's Anthropic seat costs);
these three model what a tenant owes Tokenomics, which is an entirely different
axis.
"""

from __future__ import annotations

from django.contrib.postgres.fields import ArrayField
from django.db import models

from otlp.quota import DEFAULT_BURST, DEFAULT_EXPORTS_PER_SECOND


class Immutable(RuntimeError):
    """Raised on any attempt to modify a closed BillingMeter row."""


class BillingPlan(models.Model):
    """A tier as sold on the site -- "solo", "teams" -- not a vendor seat tier."""

    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=100)
    seat_price_micros = models.BigIntegerField()
    included_requests_per_seat = models.PositiveIntegerField()
    overage_price_micros_per_100k = models.BigIntegerField()
    # Feature flags this plan grants, read by BillingFeatureHandler.
    #
    # DECISION(default): docs/commercial-model.md's open question 6 (which
    # flags are Teams-only vs. Cloud-only) is unresolved -- the site and
    # CLAUDE.md's open-core boundary disagree on paper. Wiring the handler is
    # this phase's job; the *contents* of a shipped plan's list is a founder
    # decision, not a value baked in here. `provision_plans` (management
    # command) seeds an empty list for both plans until that table exists.
    grants_features = ArrayField(models.CharField(max_length=64), default=list, blank=True)
    # What `quota._limits()` returns for a tenant on this plan -- same shape
    # and same defaults as the safety-valve otlp.quota already used before
    # billing existed, so a plan that has never set these behaves exactly
    # like the pre-billing default.
    exports_per_second = models.PositiveIntegerField(default=DEFAULT_EXPORTS_PER_SECOND)
    burst = models.PositiveIntegerField(default=DEFAULT_BURST)

    def __str__(self) -> str:
        return self.code


class BillingSubscription(models.Model):
    """A tenant's commercial relationship with Tokenomics. One per tenant."""

    class Status(models.TextChoices):
        TRIALING = "trialing", "Trialing"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        CANCELLED = "cancelled", "Cancelled"

    tenant = models.OneToOneField(
        "tenants.Tenant", on_delete=models.CASCADE, related_name="billing_subscription"
    )
    plan = models.ForeignKey(BillingPlan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.TRIALING)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_start = models.DateField()
    current_period_end = models.DateField()
    # Null: no cap, other than the plan's included/overage pricing. Set by an
    # overlay-side enterprise negotiation, never by self-serve signup.
    seat_limit = models.PositiveIntegerField(null=True, blank=True)
    # The payment provider's id for this subscription -- opaque to core.
    # Never a Stripe-shaped assumption baked in here; see billing.events.
    external_ref = models.CharField(max_length=200, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.tenant_id}:{self.plan_id}:{self.status}"


class BillingMeter(models.Model):
    """One tenant's measured seats and requests for one calendar month.

    Mutable while the month is open -- `billing.meter.roll_meter` recomputes
    it daily as the month progresses, DELETE-then-INSERT style like
    `attribution.periods` restatement is not: this is a running total, not a
    correction. Once `closed_at` is set, `save()` refuses any further write,
    the same append-only-after-the-fact guarantee `attribution.ClosedPeriod`
    gives monthly attribution snapshots -- copied here rather than imported,
    following `backend/audit/models.py`'s precedent: this app has no reason
    to depend on the attribution engine's lifecycle.
    """

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.CASCADE, related_name="billing_meters"
    )
    period = models.DateField()  # always the first of the month
    measured_seats = models.PositiveIntegerField()
    agent_requests = models.BigIntegerField()
    computed_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    # A fingerprint of what was counted, in the style of
    # `attribution.periods.digest()` -- lets a closed meter prove what it
    # counted without re-querying ClickHouse for a dispute a year later.
    source_digest = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "period"], name="billing_meter_one_per_period"
            )
        ]
        indexes = [models.Index(fields=["tenant", "period"])]

    def __str__(self) -> str:
        return f"{self.tenant_id}:{self.period:%Y-%m}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            frozen = (
                BillingMeter.objects.filter(pk=self.pk, closed_at__isnull=False)
                .values_list("pk", flat=True)
                .exists()
            )
            if frozen:
                raise Immutable(
                    f"BillingMeter {self.period:%Y-%m} is closed; it cannot be modified"
                )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.closed_at is not None:
            raise Immutable(f"BillingMeter {self.period:%Y-%m} is closed; it cannot be deleted")
        super().delete(*args, **kwargs)
