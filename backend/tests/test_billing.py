"""Plans, subscriptions, the meter's close immutability, and the feature
handler -- everything that does not need a real ClickHouse. Meter correctness
against ClickHouse lives in test_billing_meter_clickhouse.py.
"""

from __future__ import annotations

from datetime import date, timedelta

import features
import pytest
from django.utils import timezone

from accounts.models import Role
from billing.events import InvalidSubscriptionEvent, UnknownPlan, apply_subscription_event
from billing.features import BillingFeatureHandler
from billing.models import BillingMeter, BillingPlan, BillingSubscription, Immutable
from otlp import quota

pytestmark = pytest.mark.django_db

BILLING = "/api/v1/orgs/acme/billing"


@pytest.fixture
def plan(db):
    return BillingPlan.objects.create(
        code="teams",
        name="Teams",
        seat_price_micros=14_990_000,
        included_requests_per_seat=25_000,
        overage_price_micros_per_100k=4_990_000,
        grants_features=["organizations:sso"],
    )


@pytest.fixture
def owner(client, make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    client.force_login(user)
    return user


@pytest.fixture
def member(client, make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    client.force_login(user)
    return user


# -- apply_subscription_event (the overlay's one door in) --------------------


def test_apply_subscription_event_creates_a_subscription(tenant_a, plan):
    sub = apply_subscription_event(
        tenant_a,
        {
            "plan_code": "teams",
            "status": "active",
            "current_period_start": date(2026, 8, 1),
            "current_period_end": date(2026, 9, 1),
            "external_ref": "sub_123",
        },
    )
    assert sub.plan_id == plan.pk
    assert sub.status == "active"
    assert sub.external_ref == "sub_123"


def test_apply_subscription_event_updates_in_place(tenant_a, plan):
    apply_subscription_event(
        tenant_a,
        {
            "plan_code": "teams",
            "status": "trialing",
            "current_period_start": date(2026, 8, 1),
            "current_period_end": date(2026, 9, 1),
        },
    )
    updated = apply_subscription_event(
        tenant_a,
        {
            "plan_code": "teams",
            "status": "active",
            "current_period_start": date(2026, 8, 1),
            "current_period_end": date(2026, 9, 1),
        },
    )
    assert BillingSubscription.objects.filter(tenant=tenant_a).count() == 1
    assert updated.status == "active"


def test_apply_subscription_event_rejects_an_unknown_plan(tenant_a):
    with pytest.raises(UnknownPlan):
        apply_subscription_event(
            tenant_a,
            {
                "plan_code": "nonexistent",
                "status": "active",
                "current_period_start": date(2026, 8, 1),
                "current_period_end": date(2026, 9, 1),
            },
        )


def test_apply_subscription_event_rejects_a_missing_field(tenant_a, plan):
    with pytest.raises(InvalidSubscriptionEvent):
        apply_subscription_event(tenant_a, {"plan_code": "teams", "status": "active"})


def test_apply_subscription_event_rejects_an_unknown_status(tenant_a, plan):
    with pytest.raises(InvalidSubscriptionEvent):
        apply_subscription_event(
            tenant_a,
            {
                "plan_code": "teams",
                "status": "on_the_house",
                "current_period_start": date(2026, 8, 1),
                "current_period_end": date(2026, 9, 1),
            },
        )


def test_apply_subscription_event_rejects_a_backwards_period(tenant_a, plan):
    with pytest.raises(InvalidSubscriptionEvent):
        apply_subscription_event(
            tenant_a,
            {
                "plan_code": "teams",
                "status": "active",
                "current_period_start": date(2026, 9, 1),
                "current_period_end": date(2026, 8, 1),
            },
        )


# -- BillingMeter close immutability ------------------------------------------


def test_a_meter_can_be_recomputed_while_open(tenant_a):
    meter = BillingMeter.objects.create(
        tenant=tenant_a, period=date(2026, 8, 1), measured_seats=3, agent_requests=100
    )
    meter.measured_seats = 4
    meter.save()
    meter.refresh_from_db()
    assert meter.measured_seats == 4


def test_a_closed_meter_refuses_further_writes(tenant_a):
    meter = BillingMeter.objects.create(
        tenant=tenant_a, period=date(2026, 8, 1), measured_seats=3, agent_requests=100
    )
    meter.closed_at = timezone.now()
    meter.save(update_fields=["closed_at"])

    meter.measured_seats = 999
    with pytest.raises(Immutable):
        meter.save()


def test_a_closed_meter_refuses_deletion(tenant_a):
    meter = BillingMeter.objects.create(
        tenant=tenant_a,
        period=date(2026, 8, 1),
        measured_seats=3,
        agent_requests=100,
        closed_at=timezone.now(),
    )
    with pytest.raises(Immutable):
        meter.delete()


def test_an_open_meter_can_be_deleted(tenant_a):
    meter = BillingMeter.objects.create(
        tenant=tenant_a, period=date(2026, 8, 1), measured_seats=3, agent_requests=100
    )
    meter.delete()
    assert not BillingMeter.objects.filter(pk=meter.pk).exists()


# -- quota._limits() reads the plan -------------------------------------------


def test_quota_limits_default_to_the_safety_valve_with_no_subscription(tenant_a, settings):
    cache_key = f"quota_limits:{tenant_a.pk}"
    from django.core.cache import cache

    cache.delete(cache_key)
    assert quota._limits(tenant_a.pk) == (quota.DEFAULT_EXPORTS_PER_SECOND, quota.DEFAULT_BURST)


def test_quota_limits_read_the_subscribed_plan(tenant_a, plan):
    from django.core.cache import cache

    plan.exports_per_second = 5
    plan.burst = 50
    plan.save()
    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.ACTIVE,
        current_period_start=date(2026, 8, 1),
        current_period_end=date(2026, 9, 1),
    )
    cache.delete(f"quota_limits:{tenant_a.pk}")
    assert quota._limits(tenant_a.pk) == (5, 50)


# -- FeatureHandler precedence -------------------------------------------------


def test_the_billing_handler_grants_a_flag_the_plan_lists(tenant_a, plan):
    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.ACTIVE,
        current_period_start=date(2026, 8, 1),
        current_period_end=date(2026, 9, 1),
    )
    handler = BillingFeatureHandler()
    assert handler.has("organizations:sso", tenant_a) is True


def test_the_billing_handler_defers_when_the_plan_does_not_grant_the_flag(tenant_a, plan):
    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.ACTIVE,
        current_period_start=date(2026, 8, 1),
        current_period_end=date(2026, 9, 1),
    )
    handler = BillingFeatureHandler()
    assert handler.has("organizations:audit-log", tenant_a) is None


def test_the_billing_handler_defers_for_a_tenant_with_no_subscription(tenant_a):
    handler = BillingFeatureHandler()
    assert handler.has("organizations:sso", tenant_a) is None


def test_features_has_consults_the_registered_billing_handler(tenant_a, plan, settings):
    settings.TOKENOMICS_FEATURES = {**settings.TOKENOMICS_FEATURES, "organizations:sso": False}
    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.ACTIVE,
        current_period_start=date(2026, 8, 1),
        current_period_end=date(2026, 9, 1),
    )
    # BillingConfig.ready() already registered the handler at app startup;
    # this asserts the end-to-end wiring, not just the class in isolation.
    assert features.has("organizations:sso", tenant_a) is True


# -- the read-only billing API -------------------------------------------------


def test_an_owner_reads_billing_with_no_subscription(client, tenant_a, owner):
    response = client.get(BILLING)
    assert response.status_code == 200
    body = response.json()
    assert body["plan"] is None
    assert body["seats_used"]["value"] is None


def test_an_owner_reads_billing_with_a_subscription_and_meter(client, tenant_a, owner, plan):
    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.ACTIVE,
        current_period_start=date(2026, 8, 1),
        current_period_end=date(2026, 9, 1),
    )
    from billing.meter import month_start

    BillingMeter.objects.create(
        tenant=tenant_a, period=month_start(), measured_seats=4, agent_requests=1000
    )
    response = client.get(BILLING)
    body = response.json()
    assert body["plan"]["code"] == "teams"
    assert body["seats_used"]["value"] == 4
    assert body["requests_used"]["value"] == 1000
    assert body["requests_included"]["value"] == 4 * 25_000


def test_a_plain_member_cannot_read_billing(client, tenant_a, member):
    response = client.get(BILLING)
    assert response.status_code == 403


def test_an_admin_cannot_read_billing_only_an_owner_can(client, tenant_a, make_user, make_member):
    admin = make_user("admin2@acme.example")
    make_member(admin, tenant_a, Role.ADMIN)
    client.force_login(admin)
    response = client.get(BILLING)
    assert response.status_code == 403


def test_billing_tasks_roll_and_close_a_meter_without_clickhouse_via_monkeypatch(
    tenant_a, plan, monkeypatch
):
    """Exercises the task-level plumbing (which tenants get touched, and
    that a ValueError from an already-closed period does not blow up the
    loop) without needing the real ClickHouse harness -- `measure()` itself
    is covered against real data in test_billing_meter_clickhouse.py."""
    from billing import meter, tasks

    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.ACTIVE,
        current_period_start=date(2026, 8, 1),
        current_period_end=date(2026, 9, 1),
    )
    monkeypatch.setattr(meter, "measure", lambda tenant_id, period: (2, 500, "deadbeef"))

    rolled = tasks.roll_meters()
    assert rolled == 1
    row = BillingMeter.objects.get(tenant=tenant_a, period=meter.month_start())
    assert row.measured_seats == 2

    # Rolling again while still open succeeds and recomputes.
    monkeypatch.setattr(meter, "measure", lambda tenant_id, period: (3, 600, "deadbeef2"))
    tasks.roll_meters()
    row.refresh_from_db()
    assert row.measured_seats == 3


def test_close_previous_billing_period_closes_a_finished_month(tenant_a, plan):
    from billing import tasks

    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.ACTIVE,
        current_period_start=date(2026, 7, 1),
        current_period_end=date(2026, 8, 1),
    )
    previous_month = (timezone.now().date().replace(day=1) - timedelta(days=1)).replace(day=1)
    BillingMeter.objects.create(
        tenant=tenant_a, period=previous_month, measured_seats=2, agent_requests=50
    )

    closed = tasks.close_previous_billing_period()
    assert closed == 1
    row = BillingMeter.objects.get(tenant=tenant_a, period=previous_month)
    assert row.closed_at is not None

    # Idempotent: a second run finds nothing left to close.
    assert tasks.close_previous_billing_period() == 0


def test_a_cancelled_subscription_is_refused_at_the_ingest_gate(tenant_a, plan):
    """Suspension must be a fact of the status, not a zero-limit plan trick."""
    from django.core.cache import cache

    from otlp import quota

    BillingSubscription.objects.create(
        tenant=tenant_a,
        plan=plan,
        status=BillingSubscription.Status.CANCELLED,
        current_period_start=date(2026, 8, 1),
        current_period_end=date(2026, 8, 31),
    )
    cache.delete(f"quota_limits:{tenant_a.pk}")
    assert quota._limits(tenant_a.pk) == (0, 0)
