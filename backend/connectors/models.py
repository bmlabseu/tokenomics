"""Vendor-reported figures, kept alongside our own so the two can be compared.

Nothing here is ever the displayed cost. `cost_usd_vendor_micros` is a
reconciliation input; `cost_usd_derived_micros` is the product's number.
"""

from __future__ import annotations

from datetime import timedelta

from django.db import models
from django.utils import timezone

from tenants.models import Tenant

# Enterprise cost figures are revised for up to 30 days after the fact, so a
# row younger than this is provisional no matter what it says.
FINALITY_DAYS = 30


class Source(models.TextChoices):
    ADMIN_API = "admin_api", "Admin API usage report"
    ENTERPRISE_COST = "enterprise_cost", "Enterprise user cost report"
    ENTERPRISE_USAGE = "enterprise_usage", "Enterprise user usage report"


class ActorType(models.TextChoices):
    USER = "user", "User"
    API_KEY = "api_key", "API key"


class ConnectorActorDay(models.Model):
    """One (source, day, actor, model) figure as the vendor reported it."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="connector_days")
    source = models.CharField(max_length=24, choices=Source.choices)
    day = models.DateField()

    # Email for a human, key name for CI. Empty string rather than NULL so it
    # can take part in the uniqueness constraint.
    actor_key = models.CharField(max_length=320, blank=True)
    actor_type = models.CharField(max_length=16, choices=ActorType.choices, blank=True)

    # Blank when the report was not grouped by model.
    model = models.CharField(max_length=200, blank=True)

    input_tokens = models.BigIntegerField(default=0)
    output_tokens = models.BigIntegerField(default=0)
    cache_read_tokens = models.BigIntegerField(default=0)
    cache_creation_tokens = models.BigIntegerField(default=0)

    sessions = models.IntegerField(default=0)
    lines_added = models.IntegerField(default=0)
    lines_removed = models.IntegerField(default=0)
    commits = models.IntegerField(default=0)
    pull_requests = models.IntegerField(default=0)

    cost_usd_vendor_micros = models.BigIntegerField(null=True, blank=True)
    cost_usd_derived_micros = models.BigIntegerField(null=True, blank=True)
    # True when at least one token type had no price row, so the derived figure
    # is a floor rather than a total.
    derived_is_partial = models.BooleanField(default=False)

    # From the response envelope. Null for the Admin API, which does not report
    # one; those figures are treated as settling after RESETTLE_DAYS instead.
    data_refreshed_at = models.DateTimeField(null=True, blank=True)

    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "source", "day", "actor_key", "model"],
                name="connectors_actorday_unique",
            )
        ]
        indexes = [
            models.Index(fields=["tenant", "day"]),
            models.Index(fields=["tenant", "source", "day"]),
        ]

    def __str__(self) -> str:
        return f"{self.source}/{self.day}/{self.actor_key}"

    @property
    def is_provisional(self) -> bool:
        return self.day > timezone.now().date() - timedelta(days=FINALITY_DAYS)

    @property
    def delta_micros(self) -> int | None:
        """Derived minus vendor. None when either side is missing."""
        if self.cost_usd_derived_micros is None or self.cost_usd_vendor_micros is None:
            return None
        return self.cost_usd_derived_micros - self.cost_usd_vendor_micros
