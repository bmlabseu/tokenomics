"""Wire shapes for the recommendations API."""

from __future__ import annotations

from rest_framework import serializers

from recommendations.models import Recommendation


class RecommendationMetricSerializer(serializers.Serializer):
    """`analytics.queries.Metric.as_dict()`. CLAUDE.md invariant 6: every
    number in this API travels in this envelope, never bare."""

    value = serializers.FloatField(allow_null=True)
    unit = serializers.CharField()
    attribution = serializers.DictField(child=serializers.IntegerField(), required=False)
    estimated = serializers.BooleanField()
    suppressed = serializers.BooleanField()


class RecommendationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=Recommendation.Kind.choices)
    subject_kind = serializers.ChoiceField(choices=Recommendation.SubjectKind.choices)
    subject_key = serializers.CharField(allow_blank=True)
    window_start = serializers.DateField()
    window_end = serializers.DateField()
    basis = serializers.ChoiceField(choices=Recommendation.Basis.choices)
    estimated_savings = RecommendationMetricSerializer()
    evidence = serializers.DictField()
    status = serializers.ChoiceField(choices=Recommendation.Status.choices)
    verdict = serializers.ChoiceField(choices=Recommendation.Verdict.choices)
    realized_savings = RecommendationMetricSerializer(allow_null=True)
    measured_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()


class RecommendationSummarySerializer(serializers.Serializer):
    measured = serializers.IntegerField()
    estimated = serializers.IntegerField()


class RecommendationListSerializer(serializers.Serializer):
    summary = RecommendationSummarySerializer()
    recommendations = RecommendationSerializer(many=True)


class RecommendationStatusPatchSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=[
            Recommendation.Status.OPEN,
            Recommendation.Status.ACKNOWLEDGED,
            Recommendation.Status.DISMISSED,
        ]
    )


class RecommendationTestSerializer(serializers.Serializer):
    target = serializers.IntegerField()


class RecommendationTestResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()
    error = serializers.CharField(allow_blank=True)


def recommendation_to_dict(rec: Recommendation) -> dict:
    # Imported inside the function: analytics.queries importing back into
    # recommendations would be a cycle if this module were ever imported at
    # analytics's own import time, and nothing here needs it before a request
    # actually asks for a recommendation.
    from analytics.queries import Metric

    return {
        "id": rec.pk,
        "kind": rec.kind,
        "subject_kind": rec.subject_kind,
        "subject_key": rec.subject_key,
        "window_start": rec.window_start,
        "window_end": rec.window_end,
        "basis": rec.basis,
        "estimated_savings": Metric(
            rec.estimated_savings_micros,
            "usd_micros",
            estimated=(rec.basis == Recommendation.Basis.ESTIMATED),
        ).as_dict(),
        "evidence": rec.evidence,
        "status": rec.status,
        "verdict": rec.verdict,
        "realized_savings": (
            Metric(rec.realized_savings_micros, "usd_micros", estimated=True).as_dict()
            if rec.realized_savings_micros is not None
            else None
        ),
        "measured_at": rec.measured_at,
        "created_at": rec.created_at,
    }
