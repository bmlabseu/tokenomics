"""Django admin for the price book.

Every displayed cost figure traces back to one of these three tables, so an
operator investigating "why does this dashboard say $0" needs to be able to
look at them without a shell. Nothing here is editable in a way that bypasses
`pricing.reconcile.record` -- rows are inspectable, not hand-authored, because
a price typed into a form carries no provenance for `source_prices` to record.
"""

from __future__ import annotations

from django.contrib import admin

from pricing.models import ModelPrice, SeatPrice, UnpricedModel


@admin.register(ModelPrice)
class ModelPriceAdmin(admin.ModelAdmin):
    list_display = [
        "provider",
        "model",
        "token_type",
        "variant",
        "namespace",
        "usd_micros_per_million_tokens",
        "valid_from",
        "valid_to",
    ]
    list_filter = ["provider", "token_type", "variant"]
    search_fields = ["model", "provider", "namespace"]
    readonly_fields = ["source_prices", "created_at"]


@admin.register(UnpricedModel)
class UnpricedModelAdmin(admin.ModelAdmin):
    """A model string no price row matched -- the loud failure `ModelPrice`'s
    docstring promises instead of a silent zero."""

    list_display = [
        "provider",
        "model",
        "lookup_count",
        "first_seen_at",
        "last_seen_at",
        "resolved_at",
    ]
    list_filter = ["provider", "resolved_at"]
    search_fields = ["model", "provider"]
    readonly_fields = ["first_seen_at", "last_seen_at", "lookup_count"]


@admin.register(SeatPrice)
class SeatPriceAdmin(admin.ModelAdmin):
    list_display = [
        "provider",
        "plan",
        "tenant",
        "usd_micros_per_month",
        "valid_from",
        "valid_to",
    ]
    list_filter = ["provider", "plan"]
    search_fields = ["plan", "provider", "tenant__slug"]
