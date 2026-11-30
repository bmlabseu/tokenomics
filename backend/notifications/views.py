"""Notification targets, budget rules and the delivery log.

Admin-gated throughout: configuring where a budget alert goes is operational
visibility over the tenant's own data, the same level ingest-key rotation and
connector management already require.
"""

from __future__ import annotations

from django.http import Http404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasTenantAccess, IsTenantAdmin
from audit.record import Action, record
from notifications import delivery
from notifications.models import BudgetRule, Notification, NotificationTarget
from notifications.serializers import (
    BudgetRulePatchSerializer,
    BudgetRuleSerializer,
    CreateNotificationTargetSerializer,
    NotificationLogPageSerializer,
    NotificationLogSerializer,
    NotificationTargetSerializer,
    target_to_dict,
)


def _budget_rule_dict(rule: BudgetRule) -> dict:
    return {
        "id": rule.pk,
        "scope_kind": rule.scope_kind,
        "scope_key": rule.scope_key,
        "window": rule.window,
        "threshold_usd_micros": rule.threshold_usd_micros,
        "target": rule.target_id,
        "enabled": rule.enabled,
        "last_fired_at": rule.last_fired_at,
        "created_at": rule.created_at,
    }


class NotificationTargetListView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=NotificationTargetSerializer(many=True))
    def get(self, request, **kwargs):
        targets = NotificationTarget.objects.filter(tenant=request.tenant).order_by("-created_at")
        return Response({"targets": [target_to_dict(t) for t in targets]})

    @extend_schema(
        request=CreateNotificationTargetSerializer, responses=NotificationTargetSerializer
    )
    def post(self, request, **kwargs):
        params = CreateNotificationTargetSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data

        target = NotificationTarget(
            tenant=request.tenant,
            kind=data["kind"],
            address=data["address"],
            created_by=request.user,
        )
        target.set_secret(data.get("secret") or None)
        target.save()

        record(
            request,
            Action.NOTIFICATION_TARGET_CREATED,
            target,
            after={"kind": target.kind, "address": target.address},
        )
        return Response(target_to_dict(target), status=status.HTTP_201_CREATED)


class NotificationTargetDetailView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def delete(self, request, target_id, **kwargs):
        try:
            target = NotificationTarget.objects.get(pk=target_id, tenant=request.tenant)
        except NotificationTarget.DoesNotExist:
            raise Http404 from None

        before = {"kind": target.kind, "address": target.address}
        target.delete()
        record(
            request,
            Action.NOTIFICATION_TARGET_DELETED,
            "NotificationTarget",
            target_id=str(target_id),
            before=before,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class BudgetRuleListView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=BudgetRuleSerializer(many=True))
    def get(self, request, **kwargs):
        rules = BudgetRule.objects.filter(tenant=request.tenant).order_by("-created_at")
        return Response({"rules": [_budget_rule_dict(r) for r in rules]})

    @extend_schema(request=BudgetRuleSerializer, responses=BudgetRuleSerializer)
    def post(self, request, **kwargs):
        params = BudgetRuleSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data

        try:
            target = NotificationTarget.objects.get(pk=data["target_id"], tenant=request.tenant)
        except NotificationTarget.DoesNotExist:
            return Response({"target": "No such notification target."}, status=400)

        rule = BudgetRule.objects.create(
            tenant=request.tenant,
            scope_kind=data["scope_kind"],
            scope_key=data.get("scope_key", ""),
            window=data["window"],
            threshold_usd_micros=data["threshold_usd_micros"],
            target=target,
            enabled=data.get("enabled", True),
            created_by=request.user,
        )
        record(request, Action.BUDGET_RULE_CREATED, rule, after=_budget_rule_dict(rule))
        return Response(_budget_rule_dict(rule), status=status.HTTP_201_CREATED)


class BudgetRuleDetailView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def _get(self, request, rule_id) -> BudgetRule:
        try:
            return BudgetRule.objects.get(pk=rule_id, tenant=request.tenant)
        except BudgetRule.DoesNotExist:
            raise Http404 from None

    @extend_schema(request=BudgetRulePatchSerializer, responses=BudgetRuleSerializer)
    def patch(self, request, rule_id, **kwargs):
        rule = self._get(request, rule_id)
        params = BudgetRulePatchSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data

        before = _budget_rule_dict(rule)
        if "threshold_usd_micros" in data:
            rule.threshold_usd_micros = data["threshold_usd_micros"]
        if "enabled" in data:
            rule.enabled = data["enabled"]
        if "target_id" in data:
            try:
                rule.target = NotificationTarget.objects.get(
                    pk=data["target_id"], tenant=request.tenant
                )
            except NotificationTarget.DoesNotExist:
                return Response({"target": "No such notification target."}, status=400)
        rule.save()

        record(
            request, Action.BUDGET_RULE_UPDATED, rule, before=before, after=_budget_rule_dict(rule)
        )
        return Response(_budget_rule_dict(rule))

    def delete(self, request, rule_id, **kwargs):
        rule = self._get(request, rule_id)
        before = _budget_rule_dict(rule)
        rule.delete()
        record(
            request,
            Action.BUDGET_RULE_DELETED,
            "BudgetRule",
            target_id=str(rule_id),
            before=before,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class BudgetRuleTestView(APIView):
    """Send one sample alert through the rule's target, without touching
    `last_fired_at` -- a test must never count as, or block, a real firing."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def post(self, request, rule_id, **kwargs):
        try:
            rule = BudgetRule.objects.select_related("target").get(
                pk=rule_id, tenant=request.tenant
            )
        except BudgetRule.DoesNotExist:
            raise Http404 from None

        body = (
            f"This is a test of the budget alert for "
            f"{rule.get_scope_kind_display()} {rule.scope_key or request.tenant.name}. "
            f"Threshold: ${rule.threshold_usd_micros / 1_000_000:,.2f} per {rule.window}."
        )
        notification = delivery.deliver(
            rule.target,
            f"Tokenomics budget alert (test) — {request.tenant.name}",
            body,
            kind=Notification.Kind.TEST,
        )
        return Response(
            {"success": notification.success, "error": notification.error},
            status=status.HTTP_200_OK,
        )


class NotificationLogView(APIView):
    """The delivery log, newest first -- keyset-paginated like AuditListView."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "analytics"

    DEFAULT_LIMIT = 50
    MAX_LIMIT = 200

    @extend_schema(responses=NotificationLogPageSerializer)
    def get(self, request, **kwargs):
        rows = Notification.objects.filter(tenant=request.tenant)

        before = request.query_params.get("before")
        if before:
            try:
                rows = rows.filter(pk__lt=int(before))
            except ValueError:
                pass

        try:
            limit = min(int(request.query_params.get("limit", self.DEFAULT_LIMIT)), self.MAX_LIMIT)
        except ValueError:
            limit = self.DEFAULT_LIMIT
        limit = max(1, limit)

        page = list(rows[: limit + 1])
        has_more = len(page) > limit
        page = page[:limit]

        return Response(
            {
                "events": NotificationLogSerializer(page, many=True).data,
                "next_before": page[-1].pk if has_more and page else None,
            }
        )
