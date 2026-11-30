"""Wire shapes for the vendor-plans settings API."""

from __future__ import annotations

from rest_framework import serializers

from pricing.cycles import MAX_RESET_DAY, MIN_RESET_DAY
from pricing.models import VendorPlan


class VendorPlanSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    provider = serializers.CharField(max_length=32)
    label = serializers.CharField(max_length=200)
    seats = serializers.IntegerField(min_value=1)
    monthly_price_micros = serializers.IntegerField(min_value=0)
    reset_day = serializers.IntegerField(min_value=MIN_RESET_DAY, max_value=MAX_RESET_DAY)
    created_at = serializers.DateTimeField(read_only=True)


class VendorPlanPatchSerializer(serializers.Serializer):
    provider = serializers.CharField(max_length=32, required=False)
    label = serializers.CharField(max_length=200, required=False)
    seats = serializers.IntegerField(min_value=1, required=False)
    monthly_price_micros = serializers.IntegerField(min_value=0, required=False)
    reset_day = serializers.IntegerField(
        min_value=MIN_RESET_DAY, max_value=MAX_RESET_DAY, required=False
    )


def plan_to_dict(plan: VendorPlan) -> dict:
    return {
        "id": plan.pk,
        "provider": plan.provider,
        "label": plan.label,
        "seats": plan.seats,
        "monthly_price_micros": plan.monthly_price_micros,
        "reset_day": plan.reset_day,
        "created_at": plan.created_at,
    }
