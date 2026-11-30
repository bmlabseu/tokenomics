"""Vendor plan CRUD and the per-plan cycle-usage read.

Admin-gated for CRUD -- declaring what the tenant pays a vendor is the same
level of operational visibility as a seat price override or a notification
target. The usage read is open to any member: a plan's cycle standing is
exactly the kind of "are we about to blow the budget" number a whole team
should be able to check, not just an admin.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from django.http import Http404
from django.utils import timezone as django_timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasTenantAccess, IsTenantAdmin
from analytics.guard import TenantQuery
from analytics.queries import Metric
from audit.record import Action, record
from otlp.enrich import PROVIDER_BY_TOOL
from pricing import cycles
from pricing.models import VendorPlan
from pricing.serializers import VendorPlanPatchSerializer, VendorPlanSerializer, plan_to_dict

# Inverted once at import time: `fact_api_request` carries no provider column
# of its own (see `pricing.cycles`'s module docstring), only `tool`, so a
# plan's declared `provider` is scoped to the fact table by way of whichever
# tool(s) default to that provider. A provider with no entry here (a vendor
# no dialect has ever defaulted to) simply matches no rows -- reported as
# real, if unhelpful, zero spend rather than an error, the same way an
# unknown model is reported as unpriced rather than refused.
_TOOLS_BY_PROVIDER: dict[str, list[str]] = {}
for _tool, _provider in PROVIDER_BY_TOOL.items():
    if _provider:
        _TOOLS_BY_PROVIDER.setdefault(_provider, []).append(_tool)

_CYCLE_SPEND_SQL = """
SELECT sum(cost_usd_derived_micros) AS spend
FROM v_fact_billable(tenant_id = {tenant_id:String})
WHERE tenant_id = {tenant_id:String}
  AND billing_mode = 'subscription'
  AND tool IN {tools:Array(String)}
  AND ts >= {start:DateTime}
  AND ts < {end:DateTime}
"""


def _to_datetime(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _cycle_spend_micros(tenant_id: str, provider: str, start: date, end: date) -> int:
    tools = _TOOLS_BY_PROVIDER.get(provider, [])
    if not tools:
        return 0
    rows = TenantQuery(tenant_id).run(
        _CYCLE_SPEND_SQL,
        {"tools": tools, "start": _to_datetime(start), "end": _to_datetime(end)},
    )
    if not rows:
        return 0
    return int(rows[0].get("spend") or 0)


def _plan_usage(plan: VendorPlan, tenant_id: str, today: date, now: datetime) -> dict:
    start, end = cycles.cycle_bounds(plan.reset_day, today)
    plan_cost_micros = plan.seats * plan.monthly_price_micros

    spend_micros = _cycle_spend_micros(tenant_id, plan.provider, start, end)

    cycle_pace = cycles.pace(
        spend_micros, plan_cost_micros, _to_datetime(start), _to_datetime(end), now
    )
    projected_micros = cycles.projected_cycle_end_micros(spend_micros, cycle_pace, plan_cost_micros)

    pace_dict = None
    if cycle_pace is not None:
        pace_dict = {
            "expected_fraction": cycle_pace.expected_fraction,
            "delta_fraction": cycle_pace.delta_fraction,
            "projected_at_cycle_end_fraction": cycle_pace.projected_at_cycle_end,
            "exhausts_at": cycle_pace.exhausts_at,
        }

    return {
        "id": plan.pk,
        "provider": plan.provider,
        "label": plan.label,
        "seats": plan.seats,
        "monthly_price_micros": plan.monthly_price_micros,
        "reset_day": plan.reset_day,
        "cycle": {
            "start": start,
            "end": end,
            "day": cycles.day_of_cycle(start, today),
            "days": cycles.days_in_cycle(start, end),
        },
        # Measured: seats and price are what the tenant declared, not a
        # ClickHouse read -- invariant 5's "cost is derived" is about tokens,
        # not about a contract the tenant typed in themselves.
        "plan_cost": Metric(plan_cost_micros, "usd_micros", estimated=False).as_dict(),
        # Estimated: derived from our own dated pricing table over the
        # cycle's subscription-billed requests, not a vendor invoice line.
        "cycle_spend": Metric(spend_micros, "usd_micros", estimated=True).as_dict(),
        "projected": (
            Metric(projected_micros, "usd_micros", estimated=True).as_dict()
            if projected_micros is not None
            else None
        ),
        "pace": pace_dict,
    }


class VendorPlanListView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=VendorPlanSerializer(many=True))
    def get(self, request, **kwargs):
        plans = VendorPlan.objects.filter(tenant=request.tenant).order_by("-created_at")
        return Response({"plans": [plan_to_dict(p) for p in plans]})

    @extend_schema(request=VendorPlanSerializer, responses=VendorPlanSerializer)
    def post(self, request, **kwargs):
        params = VendorPlanSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data

        plan = VendorPlan.objects.create(
            tenant=request.tenant,
            provider=data["provider"],
            label=data["label"],
            seats=data["seats"],
            monthly_price_micros=data["monthly_price_micros"],
            reset_day=data["reset_day"],
        )
        record(request, Action.VENDOR_PLAN_CREATED, plan, after=plan_to_dict(plan))
        return Response(plan_to_dict(plan), status=status.HTTP_201_CREATED)


class VendorPlanDetailView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def _get(self, request, plan_id) -> VendorPlan:
        try:
            return VendorPlan.objects.get(pk=plan_id, tenant=request.tenant)
        except VendorPlan.DoesNotExist:
            raise Http404 from None

    @extend_schema(request=VendorPlanPatchSerializer, responses=VendorPlanSerializer)
    def patch(self, request, plan_id, **kwargs):
        plan = self._get(request, plan_id)
        params = VendorPlanPatchSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data

        before = plan_to_dict(plan)
        for field in ("provider", "label", "seats", "monthly_price_micros", "reset_day"):
            if field in data:
                setattr(plan, field, data[field])
        plan.save()

        record(request, Action.VENDOR_PLAN_UPDATED, plan, before=before, after=plan_to_dict(plan))
        return Response(plan_to_dict(plan))

    def delete(self, request, plan_id, **kwargs):
        plan = self._get(request, plan_id)
        before = plan_to_dict(plan)
        plan.delete()
        record(
            request,
            Action.VENDOR_PLAN_DELETED,
            "VendorPlan",
            target_id=str(plan_id),
            before=before,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class VendorPlanUsageView(APIView):
    """Every plan's current vendor cycle, with subscription spend and pace.

    Any member, not admin-only: seeing whether the org is about to blow a
    subscription's cycle is the kind of number a whole team should be able to
    check, and nothing here is per-developer (invariant 8 does not apply --
    the grain is org-wide subscription spend, never an individual).
    """

    permission_classes = [HasTenantAccess]
    throttle_scope = "analytics"

    @extend_schema(responses=None)
    def get(self, request, **kwargs):
        now = django_timezone.now()
        today = now.date()
        plans = VendorPlan.objects.filter(tenant=request.tenant).order_by("-created_at")
        return Response(
            {"plans": [_plan_usage(plan, str(request.tenant.pk), today, now) for plan in plans]}
        )
