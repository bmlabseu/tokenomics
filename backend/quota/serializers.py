"""Response shapes, for the schema only.

`QuotaView` reads ClickHouse via `quota.queries.latest_snapshots` and returns
plain dicts; these exist so drf-spectacular emits a real response body
instead of an empty object, the same reason `analytics.serializers` exists
for the dashboard API. Not shared with it on purpose -- see this module's
own package docstring in `quota/queries.py`.
"""

from __future__ import annotations

from rest_framework import serializers


class QuotaMetricSerializer(serializers.Serializer):
    """The envelope every numeric field travels in (CLAUDE.md invariant 6)."""

    value = serializers.FloatField(allow_null=True, help_text="Null when nothing was measured.")
    unit = serializers.CharField()
    attribution = serializers.DictField(required=False)
    estimated = serializers.BooleanField()
    suppressed = serializers.BooleanField()


class QuotaPaceSerializer(serializers.Serializer):
    """Linear-projection guardrails; see `quota.pace.compute_pace`."""

    expected_fraction = serializers.FloatField()
    delta_fraction = serializers.FloatField()
    projected_at_reset = serializers.FloatField()
    exhausts_at = serializers.DateTimeField(allow_null=True)


class QuotaSnapshotSerializer(serializers.Serializer):
    """One (provider, window_kind)'s most recently reported reading."""

    provider = serializers.CharField()
    window_kind = serializers.CharField()
    used = QuotaMetricSerializer()
    limit = QuotaMetricSerializer()
    resets_at = serializers.DateTimeField(allow_null=True)
    captured_at = serializers.DateTimeField(allow_null=True)
    source = serializers.CharField()
    pace = QuotaPaceSerializer(allow_null=True)


class QuotaResponseSerializer(serializers.Serializer):
    snapshots = QuotaSnapshotSerializer(many=True)
