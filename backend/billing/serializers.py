"""Wire shape for the read-only billing surface."""

from __future__ import annotations

from rest_framework import serializers


class MetricSerializer(serializers.Serializer):
    """Mirrors `analytics.queries.Metric.as_dict()` -- invariant 6: every
    number ships in an envelope, and this one is no exception just because
    it is a seat count rather than a cost figure."""

    value = serializers.IntegerField(allow_null=True)
    unit = serializers.CharField()
    attribution = serializers.DictField(child=serializers.IntegerField())
    estimated = serializers.BooleanField()
    suppressed = serializers.BooleanField()


class BillingPlanSerializer(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()
    seat_price_micros = serializers.IntegerField()
    included_requests_per_seat = serializers.IntegerField()
    overage_price_micros_per_100k = serializers.IntegerField()


class BillingResponseSerializer(serializers.Serializer):
    plan = BillingPlanSerializer(allow_null=True)
    status = serializers.CharField(allow_null=True)
    trial_ends_at = serializers.DateTimeField(allow_null=True)
    current_period_start = serializers.DateField(allow_null=True)
    current_period_end = serializers.DateField(allow_null=True)
    seat_limit = serializers.IntegerField(allow_null=True)
    seats_used = MetricSerializer()
    requests_used = MetricSerializer()
    requests_included = MetricSerializer()
    meter_closed = serializers.BooleanField()
