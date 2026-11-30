"""Read-only billing surface: plan, subscription, current meter.

Owner-gated, per `docs/commercial-model.md`'s recommendation: this is the
first feature that gives `Role.BILLING` a reason to exist, but phase 1 keeps
the read to owners only, matching the read-API-key issuance and data-policy
surfaces this level of visibility already sits beside.
"""

from __future__ import annotations

from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasTenantAccess, IsTenantOwner
from analytics.queries import Metric
from billing.meter import month_start
from billing.models import BillingMeter, BillingSubscription
from billing.serializers import BillingResponseSerializer

_NO_DATA = Metric(None, "count").as_dict()


class BillingView(APIView):
    permission_classes = [HasTenantAccess, IsTenantOwner]
    throttle_scope = "analytics"

    @extend_schema(responses=BillingResponseSerializer)
    def get(self, request, **kwargs):
        try:
            subscription = BillingSubscription.objects.select_related("plan").get(
                tenant=request.tenant
            )
        except BillingSubscription.DoesNotExist:
            subscription = None

        period = month_start()
        meter_row = BillingMeter.objects.filter(tenant=request.tenant, period=period).first()

        plan = None
        if subscription:
            plan = {
                "code": subscription.plan.code,
                "name": subscription.plan.name,
                "seat_price_micros": subscription.plan.seat_price_micros,
                "included_requests_per_seat": subscription.plan.included_requests_per_seat,
                "overage_price_micros_per_100k": subscription.plan.overage_price_micros_per_100k,
            }

        # Measured, never estimated: `measured_seats`/`agent_requests` are an
        # exact `uniqExact`/`count()` over the period's rows, not a sampled
        # or projected figure -- only their *absence* (no meter row yet) is
        # "no data", which the envelope's `value: null` already expresses.
        seats_used = _NO_DATA
        requests_used = _NO_DATA
        requests_included = _NO_DATA
        if meter_row is not None:
            seats_used = Metric(meter_row.measured_seats, "count").as_dict()
            requests_used = Metric(meter_row.agent_requests, "count").as_dict()
            if subscription is not None:
                included = subscription.plan.included_requests_per_seat * meter_row.measured_seats
                requests_included = Metric(included, "count").as_dict()

        return Response(
            {
                "plan": plan,
                "status": subscription.status if subscription else None,
                "trial_ends_at": subscription.trial_ends_at if subscription else None,
                "current_period_start": (
                    subscription.current_period_start if subscription else None
                ),
                "current_period_end": subscription.current_period_end if subscription else None,
                "seat_limit": subscription.seat_limit if subscription else None,
                "seats_used": seats_used,
                "requests_used": requests_used,
                "requests_included": requests_included,
                "meter_closed": bool(meter_row and meter_row.closed_at is not None),
            }
        )
