"""Vendor plan cycle math (pure), CRUD API, and audit wiring.

ClickHouse-backed cycle spend is `test_vendor_plans_clickhouse.py`, following
the same split as `test_notifications_api.py` / `test_notifications_clickhouse.py`
-- mocking ClickHouse gives false confidence about exactly the things that
break.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

import pytest

from accounts.models import Role
from audit.models import AuditEvent
from pricing import cycles
from pricing.models import VendorPlan

pytestmark = pytest.mark.django_db

# ---------------------------------------------------------------------------
# Cycle bounds (pricing.cycles.cycle_bounds / clamp_reset_day)
# ---------------------------------------------------------------------------


class TestClampResetDay:
    def test_within_range_is_unchanged(self):
        assert cycles.clamp_reset_day(15) == 15

    def test_none_defaults_to_the_first(self):
        assert cycles.clamp_reset_day(None) == 1

    def test_above_28_clamps_to_28(self):
        assert cycles.clamp_reset_day(31) == 28

    def test_below_1_clamps_to_1(self):
        assert cycles.clamp_reset_day(0) == 1


class TestCycleBounds:
    def test_on_the_reset_day_the_cycle_starts_today(self):
        start, end = cycles.cycle_bounds(15, date(2026, 8, 15))
        assert (start, end) == (date(2026, 8, 15), date(2026, 9, 15))

    def test_after_the_reset_day_the_cycle_started_this_month(self):
        start, end = cycles.cycle_bounds(15, date(2026, 8, 27))
        assert (start, end) == (date(2026, 8, 15), date(2026, 9, 15))

    def test_before_the_reset_day_the_cycle_started_last_month(self):
        start, end = cycles.cycle_bounds(15, date(2026, 8, 10))
        assert (start, end) == (date(2026, 7, 15), date(2026, 8, 15))

    def test_reset_day_1_matches_the_calendar_month(self):
        start, end = cycles.cycle_bounds(1, date(2026, 8, 27))
        assert (start, end) == (date(2026, 8, 1), date(2026, 9, 1))

    def test_january_31_with_reset_day_28_rolls_into_february(self):
        """The month-length edge case: Jan 31 >= reset_day 28, so the cycle
        already rolled over. There is no 31st to preserve -- the boundary is
        the same day-of-month every cycle, not "the day the reset would fall
        on if the month were long enough"."""
        start, end = cycles.cycle_bounds(28, date(2026, 1, 31))
        assert (start, end) == (date(2026, 1, 28), date(2026, 2, 28))

    def test_a_reset_day_of_31_is_clamped_to_28_first(self):
        """`VendorPlan.reset_day` is DB-constrained to 1-28, but `cycle_bounds`
        clamps defensively for any caller that bypasses the model."""
        assert cycles.cycle_bounds(31, date(2026, 1, 31)) == cycles.cycle_bounds(
            28, date(2026, 1, 31)
        )

    def test_before_the_reset_day_crosses_a_year_boundary(self):
        start, end = cycles.cycle_bounds(15, date(2026, 1, 5))
        assert (start, end) == (date(2025, 12, 15), date(2026, 1, 15))

    def test_on_the_reset_day_crossing_december_into_january(self):
        start, end = cycles.cycle_bounds(25, date(2026, 12, 25))
        assert (start, end) == (date(2026, 12, 25), date(2027, 1, 25))

    def test_end_is_exclusive(self):
        # A request timestamped exactly at `end` belongs to the *next* cycle,
        # matching every other [start, end) window in this codebase.
        _, end = cycles.cycle_bounds(15, date(2026, 8, 15))
        assert cycles.cycle_bounds(15, end)[0] == end


class TestDayAndDaysInCycle:
    def test_days_in_cycle_spans_a_31_day_month(self):
        start, end = date(2026, 8, 15), date(2026, 9, 15)
        assert cycles.days_in_cycle(start, end) == 31

    def test_day_of_cycle_is_1_indexed(self):
        start = date(2026, 8, 15)
        assert cycles.day_of_cycle(start, date(2026, 8, 15)) == 1
        assert cycles.day_of_cycle(start, date(2026, 9, 1)) == 18


# ---------------------------------------------------------------------------
# Pace (pricing.cycles.pace)
# ---------------------------------------------------------------------------


def _dt(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 8, day, hour, tzinfo=UTC)


CYCLE_START = _dt(1)
CYCLE_END = _dt(31)  # 30-day window


class TestPace:
    def test_no_pace_before_3_percent_of_the_window_has_elapsed(self):
        # 30-day window; less than ~21.6 hours in is under 3%.
        now = CYCLE_START + timedelta(hours=10)
        assert cycles.pace(1_000_000, 100_000_000, CYCLE_START, CYCLE_END, now) is None

    def test_pace_appears_once_past_the_3_percent_floor(self):
        now = CYCLE_START + timedelta(days=1)  # 1/30 ~= 3.3%
        result = cycles.pace(3_000_000, 100_000_000, CYCLE_START, CYCLE_END, now)
        assert result is not None
        assert result.expected_fraction == pytest.approx(1 / 30)

    def test_on_pace_spend_has_a_near_zero_delta(self):
        now = CYCLE_START + timedelta(days=15)  # halfway
        result = cycles.pace(50_000_000, 100_000_000, CYCLE_START, CYCLE_END, now)
        assert result.delta_fraction == pytest.approx(0.0, abs=1e-9)
        assert result.projected_at_cycle_end == pytest.approx(1.0, abs=1e-6)

    def test_no_pace_when_now_is_before_the_window_starts(self):
        now = CYCLE_START - timedelta(days=1)
        assert cycles.pace(1_000_000, 100_000_000, CYCLE_START, CYCLE_END, now) is None

    def test_no_pace_when_now_is_at_or_past_the_window_end(self):
        assert cycles.pace(1_000_000, 100_000_000, CYCLE_START, CYCLE_END, CYCLE_END) is None
        after_end = CYCLE_END + timedelta(days=1)
        assert cycles.pace(1_000_000, 100_000_000, CYCLE_START, CYCLE_END, after_end) is None

    def test_no_pace_for_a_non_positive_window(self):
        assert cycles.pace(1_000_000, 100_000_000, CYCLE_END, CYCLE_START, CYCLE_START) is None
        assert cycles.pace(1_000_000, 100_000_000, CYCLE_START, CYCLE_START, CYCLE_START) is None

    def test_no_pace_when_the_plan_has_no_price(self):
        now = CYCLE_START + timedelta(days=15)
        assert cycles.pace(1_000_000, 0, CYCLE_START, CYCLE_END, now) is None

    def test_nan_used_fraction_yields_no_pace_not_a_nan_pace(self):
        now = CYCLE_START + timedelta(days=15)
        result = cycles.pace(math.nan, 100_000_000, CYCLE_START, CYCLE_END, now)
        assert result is None

    def test_no_pace_once_the_plan_is_already_spent_through(self):
        now = CYCLE_START + timedelta(days=15)
        result = cycles.pace(100_000_000, 100_000_000, CYCLE_START, CYCLE_END, now)
        assert result is None

    def test_no_exhaustion_eta_on_windows_at_or_under_6_hours(self):
        short_end = CYCLE_START + timedelta(hours=6)
        # One burst 10 minutes in, already ahead of pace enough to overflow
        # a whole-window linear projection.
        now = CYCLE_START + timedelta(minutes=15)
        result = cycles.pace(90_000_000, 100_000_000, CYCLE_START, short_end, now)
        assert result is not None
        assert result.projected_at_cycle_end > 1
        assert result.exhausts_at is None

    def test_exhaustion_eta_appears_on_a_longer_window_once_overflowing(self):
        now = CYCLE_START + timedelta(days=10)
        # 60% spent 1/3 of the way through a 30-day cycle -- well over pace.
        result = cycles.pace(60_000_000, 100_000_000, CYCLE_START, CYCLE_END, now)
        assert result is not None
        assert result.projected_at_cycle_end > 1
        assert result.exhausts_at is not None
        assert CYCLE_START < result.exhausts_at < CYCLE_END

    def test_projected_cycle_end_micros_is_none_without_a_pace(self):
        assert cycles.projected_cycle_end_micros(1_000_000, None, 100_000_000) is None

    def test_projected_cycle_end_micros_converts_the_fraction_back_to_money(self):
        now = CYCLE_START + timedelta(days=15)
        result = cycles.pace(50_000_000, 100_000_000, CYCLE_START, CYCLE_END, now)
        projected = cycles.projected_cycle_end_micros(50_000_000, result, 100_000_000)
        assert projected == pytest.approx(100_000_000, abs=1)


# ---------------------------------------------------------------------------
# API: CRUD, admin gating, audit
# ---------------------------------------------------------------------------

PLANS = "/api/v1/orgs/acme/settings/vendor-plans"


@pytest.fixture
def admin(client, make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    client.force_login(user)
    return user


@pytest.fixture
def member(client, make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    client.force_login(user)
    return user


def _payload(**overrides) -> dict:
    payload = {
        "provider": "anthropic",
        "label": "40x Claude Max",
        "seats": 40,
        "monthly_price_micros": 90_000_000,
        "reset_day": 15,
    }
    payload.update(overrides)
    return payload


def test_an_admin_can_create_and_list_a_vendor_plan(client, tenant_a, admin):
    response = client.post(PLANS, _payload(), content_type="application/json")
    assert response.status_code == 201
    body = response.json()
    assert body["provider"] == "anthropic"
    assert body["seats"] == 40
    assert body["reset_day"] == 15

    listed = client.get(PLANS).json()["plans"]
    assert len(listed) == 1


def test_a_plain_member_cannot_create_a_vendor_plan(client, tenant_a, member):
    response = client.post(PLANS, _payload(), content_type="application/json")
    assert response.status_code == 403


def test_reset_day_out_of_range_is_rejected(client, tenant_a, admin):
    response = client.post(PLANS, _payload(reset_day=29), content_type="application/json")
    assert response.status_code == 400
    response = client.post(PLANS, _payload(reset_day=0), content_type="application/json")
    assert response.status_code == 400


def test_creating_a_vendor_plan_is_audited(client, tenant_a, admin):
    response = client.post(PLANS, _payload(), content_type="application/json")
    assert response.status_code == 201

    event = AuditEvent.objects.get(tenant=tenant_a, action="vendor_plan.created")
    assert event.after["label"] == "40x Claude Max"
    assert event.after["seats"] == 40


def test_a_vendor_plan_can_be_patched_and_is_audited(client, tenant_a, admin):
    created = client.post(PLANS, _payload(), content_type="application/json").json()
    plan_id = created["id"]

    patched = client.patch(f"{PLANS}/{plan_id}", {"seats": 45}, content_type="application/json")
    assert patched.status_code == 200
    assert patched.json()["seats"] == 45
    assert AuditEvent.objects.filter(tenant=tenant_a, action="vendor_plan.updated").exists()


def test_a_vendor_plan_can_be_deleted_and_is_audited(client, tenant_a, admin):
    created = client.post(PLANS, _payload(), content_type="application/json").json()
    plan_id = created["id"]

    deleted = client.delete(f"{PLANS}/{plan_id}")
    assert deleted.status_code == 204
    assert not VendorPlan.objects.filter(pk=plan_id).exists()
    assert AuditEvent.objects.filter(tenant=tenant_a, action="vendor_plan.deleted").exists()


def test_vendor_plans_never_leak_across_tenants(client, tenant_a, tenant_b, admin):
    VendorPlan.objects.create(
        tenant=tenant_b,
        provider="anthropic",
        label="Globex plan",
        seats=5,
        monthly_price_micros=20_000_000,
        reset_day=1,
    )
    response = client.get(PLANS)
    assert response.json()["plans"] == []


def test_a_plain_member_gets_404_not_403_for_a_foreign_tenant(client, tenant_b, member):
    """Invariant 3: a 403 would confirm the tenant exists."""
    response = client.get(f"/api/v1/orgs/{tenant_b.slug}/settings/vendor-plans")
    assert response.status_code == 404


def test_the_check_constraint_rejects_an_out_of_range_reset_day_at_the_db_layer(tenant_a):
    from django.db import IntegrityError

    with pytest.raises(IntegrityError):
        VendorPlan.objects.create(
            tenant=tenant_a,
            provider="anthropic",
            label="bad",
            seats=1,
            monthly_price_micros=1,
            reset_day=29,
        )
