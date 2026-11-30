"""Recommendations: the panel's list, admin status changes, and a test-fire
delivery endpoint.

Admin-gated for writes, like `notifications.views` -- changing what a
recommendation's status is (and therefore what a weekly digest sends) is
operational visibility over the tenant's own data, the same level budget-rule
management already requires. The list itself is open to any membership, like
every other analytics surface: there is nothing developer-grain in it to
suppress (see `models.py`'s module docstring).
"""

from __future__ import annotations

from django.http import Http404
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import CanReadAnalytics, HasTenantAccess, IsTenantAdmin
from audit.record import Action, record
from notifications import delivery
from notifications.models import Notification, NotificationTarget
from recommendations.models import Recommendation, RecommendationEvent
from recommendations.serializers import (
    RecommendationListSerializer,
    RecommendationStatusPatchSerializer,
    RecommendationTestResponseSerializer,
    RecommendationTestSerializer,
    recommendation_to_dict,
)


class RecommendationListView(APIView):
    permission_classes = [HasTenantAccess, CanReadAnalytics]
    throttle_scope = "analytics"

    @extend_schema(responses=RecommendationListSerializer)
    def get(self, request, **kwargs):
        # Dismissed findings are the one status excluded by default: an admin
        # dismissed it precisely so it stops showing up, and the summary
        # counts below only make sense over what is actually on screen.
        rows = list(
            Recommendation.objects.filter(tenant=request.tenant).exclude(
                status=Recommendation.Status.DISMISSED
            )
        )
        measured = sum(1 for row in rows if row.basis == Recommendation.Basis.MEASURED)
        estimated = sum(1 for row in rows if row.basis == Recommendation.Basis.ESTIMATED)
        return Response(
            {
                "summary": {"measured": measured, "estimated": estimated},
                "recommendations": [recommendation_to_dict(row) for row in rows],
            }
        )


class RecommendationStatusView(APIView):
    """Move a recommendation between `open`, `acknowledged` and `dismissed`.

    `informational` is never a valid request body here -- it is a detector's
    own terminal state (`engine._status_for`'s auto-downgrade), not one an
    admin can set or clear through this endpoint.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def _get(self, request, recommendation_id) -> Recommendation:
        try:
            return Recommendation.objects.get(pk=recommendation_id, tenant=request.tenant)
        except Recommendation.DoesNotExist:
            raise Http404 from None

    @extend_schema(
        request=RecommendationStatusPatchSerializer, responses=RecommendationListSerializer
    )
    def post(self, request, recommendation_id, **kwargs):
        rec = self._get(request, recommendation_id)
        params = RecommendationStatusPatchSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        new_status = params.validated_data["status"]

        before_status = rec.status
        rec.status = new_status
        rec.save(update_fields=["status", "updated_at"])

        RecommendationEvent.objects.create(
            tenant=request.tenant,
            recommendation=rec,
            kind=RecommendationEvent.Kind.STATUS_CHANGED,
            from_value=before_status,
            to_value=new_status,
            actor=request.user if getattr(request.user, "pk", None) else None,
            actor_label=getattr(request.user, "email", "") or str(request.user),
        )
        record(
            request,
            Action.RECOMMENDATION_STATUS_CHANGED,
            rec,
            before={"status": before_status},
            after={"status": new_status},
        )
        return Response(recommendation_to_dict(rec))


class RecommendationTestView(APIView):
    """Send one sample delivery through a target, without touching the
    recommendation's own status or verdict -- mirrors
    `notifications.views.BudgetRuleTestView`: a test must never count as, or
    be mistaken for, a real delivery."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(
        request=RecommendationTestSerializer, responses=RecommendationTestResponseSerializer
    )
    def post(self, request, recommendation_id, **kwargs):
        try:
            rec = Recommendation.objects.get(pk=recommendation_id, tenant=request.tenant)
        except Recommendation.DoesNotExist:
            raise Http404 from None

        params = RecommendationTestSerializer(data=request.data)
        params.is_valid(raise_exception=True)

        try:
            target = NotificationTarget.objects.get(
                pk=params.validated_data["target"], tenant=request.tenant
            )
        except NotificationTarget.DoesNotExist:
            return Response({"target": "No such notification target."}, status=400)

        body = (
            f"This is a test of recommendation delivery for "
            f"{rec.get_kind_display()} ({rec.subject_kind}:{rec.subject_key or 'org'})."
        )
        notification = delivery.deliver(
            target,
            f"Tokenomics recommendation (test) — {request.tenant.name}",
            body,
            kind=Notification.Kind.TEST,
        )
        return Response({"success": notification.success, "error": notification.error})
