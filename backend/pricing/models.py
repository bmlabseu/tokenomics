"""Dated model pricing -- the table every displayed cost figure is derived from.

Cost is ours, not the vendor's: Claude Code's `cost_usd` is a client-side
estimate and most other agents emit nothing at all.
"""

from __future__ import annotations

from django.db import models
from django.utils import timezone


class TokenType(models.TextChoices):
    INPUT = "input", "Input"
    OUTPUT = "output", "Output"
    CACHE_READ = "cache_read", "Cache read"
    # Anthropic charges 1.25x input for a 5-minute cache write and 2x for a
    # 1-hour one. Collapsing them would understate 1h writes by 1.6x wherever a
    # source reports the split (the Enterprise usage report does; the Admin API
    # reports a single undifferentiated figure, which lands on CACHE_CREATION).
    #
    # Claude Code's `token.usage` metric is the same: one `cacheCreation` type
    # with no duration. Pricing it at the 5-minute rate is the floor, not the
    # answer -- measured against a real session it understated the vendor's own
    # figure by 10%, consistent with about half the writes being 1-hour. So a
    # cost derived from these tokens is flagged incomplete rather than reported
    # as exact.
    CACHE_CREATION = "cache_creation", "Cache creation (5 minute)"
    CACHE_CREATION_1H = "cache_creation_1h", "Cache creation (1 hour)"
    # Extended-thinking tokens. Its own rung because some providers bill them at
    # a rate that is neither input nor output; folding them into output would be
    # a guess dressed up as a number.
    REASONING = "reasoning", "Reasoning (extended thinking)"


class ModelPrice(models.Model):
    """One price for one token type of one model, over one date interval."""

    provider = models.CharField(max_length=32, default="anthropic")

    # NULL is the global price book. A value scopes the row to one tenant's
    # negotiated rates and beats the global row outright.
    # NULL, not "": the two partial unique constraints below rely on NULL being
    # distinct in a PostgreSQL unique index.
    namespace = models.CharField(  # noqa: DJ001
        max_length=64, null=True, blank=True, db_index=True
    )

    # The raw string as it appears in telemetry (`claude-opus-4-5-20251101`), or
    # a trailing-`*` prefix pattern (`claude-opus-4-5*`) that catches dated
    # snapshots we have not seen yet. Without the pattern rung a new snapshot
    # falls through to unpriced on the day it ships.
    model = models.CharField(max_length=200)

    token_type = models.CharField(max_length=20, choices=TokenType.choices)

    # Which published rate table this row belongs to, when a vendor prints more
    # than one for the same model. Empty is the standard table.
    #
    # Two real cases, and they are the same shape:
    #   "fast"         Anthropic's fast mode -- Opus 5 and 4.8 bill $10 input
    #                  and $50 output with speed="fast".
    #   "gt_200k"      Gemini charges more once a prompt passes 200k tokens;
    #                  Gemini 2.5 Pro is $1.25/MTok input below and $2.50 above.
    #
    # A variant and not a multiplier because the vendor publishes it as its own
    # rate table, and because other multipliers then apply on top of it -- a
    # fast 5-minute cache write is 1.25x the fast input rate, not the standard
    # one. Modifiers that genuinely scale a price (batch, data residency)
    # stay multipliers in pricing.lookup: they apply uniformly to every model,
    # and a row per combination would be a row explosion with nothing to check
    # it against.
    variant = models.CharField(max_length=24, blank=True, default="")

    # $3.00/MTok is 3_000_000. Integer because float accumulation over millions
    # of rows drifts visibly on a page a CFO reads.
    usd_micros_per_million_tokens = models.BigIntegerField()

    valid_from = models.DateField()
    # Exclusive: a successor row's valid_from is this same date, so contiguous
    # rows neither overlap nor leave a one-day hole.
    valid_to = models.DateField(null=True, blank=True)

    source = models.CharField(max_length=500)

    # How this number was derived, as data rather than as prose: every source
    # consulted, what each one said, and which of them agreed. Trust in the
    # figure is the buying criterion, so the derivation has to be inspectable.
    # Shape is pricing.reconcile.audit().
    source_prices = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # Two partial constraints rather than one: NULLs are distinct in a
            # PostgreSQL unique index, so a single constraint would let the same
            # global price be inserted any number of times.
            models.UniqueConstraint(
                fields=["provider", "model", "token_type", "variant", "valid_from"],
                condition=models.Q(namespace__isnull=True),
                name="pricing_modelprice_unique_version",
            ),
            models.UniqueConstraint(
                fields=["provider", "namespace", "model", "token_type", "variant", "valid_from"],
                condition=models.Q(namespace__isnull=False),
                name="pricing_modelprice_unique_ns_version",
            ),
            models.CheckConstraint(
                condition=models.Q(valid_to__isnull=True)
                | models.Q(valid_to__gt=models.F("valid_from")),
                name="pricing_modelprice_valid_range",
            ),
        ]
        indexes = [
            models.Index(fields=["provider", "token_type", "valid_from"]),
            models.Index(fields=["namespace", "provider", "token_type", "valid_from"]),
        ]

    def __str__(self) -> str:
        scope = self.namespace or "global"
        return f"{scope}:{self.provider}/{self.model}/{self.token_type}@{self.valid_from}"

    @property
    def is_pattern(self) -> bool:
        return self.model.endswith("*")

    @property
    def agreeing_sources(self) -> list[str]:
        return list((self.source_prices or {}).get("agreed", []))


class UnpricedModel(models.Model):
    """A model string no price row matched.

    Exists so the failure is loud. Silently pricing an unknown model at zero
    makes a whole dashboard quietly wrong with no error anywhere.
    """

    provider = models.CharField(max_length=32)
    model = models.CharField(max_length=200)

    first_seen_at = models.DateTimeField(auto_now_add=True)
    # Not auto_now: it is bumped by a bulk update() that would bypass it.
    last_seen_at = models.DateTimeField(default=timezone.now)
    # Counts lookups that reached the database, not tokens -- the lookup cache
    # absorbs most repeats.
    lookup_count = models.PositiveIntegerField(default=0)

    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "model"], name="pricing_unpricedmodel_unique"
            )
        ]

    def __str__(self) -> str:
        return f"{self.provider}/{self.model}"


class SeatPrice(models.Model):
    """What a subscription seat costs per month.

    Separate from ModelPrice because it is a different kind of fact: a seat is
    billed per person per month regardless of use, so it cannot be derived from
    tokens and does not belong in a per-token table.

    Tenant-overridable, and that is the point. Anthropic publishes Pro and Team
    seat prices, but Max 20x and Enterprise are "contact sales" -- and any
    customer with a negotiated rate knows their own number better than we do.
    A plan with no price here is reported as unpriced rather than assumed free,
    because a missing seat cost would silently inflate the saving.
    """

    # NULL is the published default. A value is one tenant's negotiated rate.
    tenant = models.ForeignKey(
        "tenants.Tenant",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="seat_prices",
    )
    provider = models.CharField(max_length=32, default="anthropic")
    # Matches Developer.billing_plan: pro, max, team, enterprise.
    plan = models.CharField(max_length=32)

    usd_micros_per_month = models.BigIntegerField()

    valid_from = models.DateField()
    valid_to = models.DateField(null=True, blank=True)
    source = models.CharField(max_length=500)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "plan", "valid_from"],
                condition=models.Q(tenant__isnull=True),
                name="pricing_seatprice_unique_default",
            ),
            models.UniqueConstraint(
                fields=["tenant", "provider", "plan", "valid_from"],
                condition=models.Q(tenant__isnull=False),
                name="pricing_seatprice_unique_tenant",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider}/{self.plan}"


class VendorPlan(models.Model):
    """A tenant's declared vendor subscription contract.

    Distinct from `SeatPrice`: a `SeatPrice` is Tokenomics's own costing input --
    what we charge, or what a published/negotiated rate says a seat costs, for
    turning tokens into a comparison figure. A `VendorPlan` is the other side
    of that -- what the tenant actually told us they pay their *vendor*
    ("40 Claude Max seats, EUR 90/seat/month, cycle resets on the 15th"), which
    exists to show how a subscription's own billing cycle is tracking, not to
    price anything. Nothing here feeds `pricing.lookup`.
    """

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.CASCADE, related_name="vendor_plans"
    )
    # Matches `otlp.enrich.PROVIDER_BY_TOOL`'s vocabulary ("anthropic",
    # "openai", ...) -- the cycle-usage endpoint maps this back to the `tool`
    # values `fact_api_request` actually carries (see `pricing.cycles`'s
    # module docstring for why the fact table has no provider column of its
    # own to filter on directly).
    provider = models.CharField(max_length=32)
    # Free text the tenant chooses for their own plan ("40x Claude Max",
    # "Eng team Cursor Pro") -- there is no fixed catalogue of vendor plan
    # names to choose from, unlike SeatPrice.plan which matches
    # Developer.billing_plan.
    label = models.CharField(max_length=200)
    seats = models.PositiveIntegerField()
    # Per seat, per month, in the vendor's own billing cycle -- not prorated
    # to a calendar month. $90.00/seat/month is 90_000_000.
    monthly_price_micros = models.BigIntegerField()
    # The vendor's cycle anchor day of month, clamped 1-28 so every calendar
    # month has that date -- see `pricing.cycles.clamp_reset_day` for why 28
    # rather than a per-month "last valid day" rule.
    reset_day = models.PositiveSmallIntegerField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(reset_day__gte=1) & models.Q(reset_day__lte=28),
                name="pricing_vendorplan_reset_day_range",
            ),
        ]
        indexes = [models.Index(fields=["tenant", "provider"])]

    def __str__(self) -> str:
        return f"{self.tenant_id}:{self.provider}/{self.label}"
