"""Actual spend: metered money plus what the seats cost.

The trap this guards is double-counting. A seat has already paid for its
tokens, so adding their API-rate value to the seat bill invoices the same work
twice -- and the resulting total looks plausible, which is why it needs a test
rather than a comment.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
from django.utils import timezone

from analytics import spend
from pricing.models import SeatPrice
from tenants.models import Developer, Tenant

pytestmark = pytest.mark.django_db

START, END = date(2026, 8, 1), date(2026, 8, 30)  # 30 days: one whole month


@pytest.fixture
def tenant(db):
    t = Tenant.objects.create(slug="acme", name="Acme")
    SeatPrice.objects.create(
        provider="anthropic",
        plan="max",
        usd_micros_per_month=100_000_000,
        valid_from=date(2025, 1, 1),
        source="test",
    )
    return t


def seat(tenant, plan="max", mode="subscription", since=None):
    """A developer plus the plan period that makes them a seat.

    Seat cost reads the dated history, not the developer's current plan, so a
    fixture that only sets the current value would look like no seat at all.
    """
    from identity.plan_history import record

    developer = Developer.objects.create(
        tenant=tenant, display_name="Dev", billing_mode=mode, billing_plan=plan
    )
    record(
        developer,
        billing_mode=mode,
        plan=plan,
        effective_from=since or timezone.make_aware(datetime(2026, 1, 1)),
    )
    return developer


def test_a_seat_costs_its_monthly_price_over_a_month(tenant):
    seat(tenant)

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["subscription_micros"] == 100_000_000
    assert result["seats"] == 1


def test_seat_covered_tokens_are_never_added_to_the_total(tenant):
    """The seat already paid for them; adding both bills the work twice."""
    seat(tenant)

    result = spend.actual_spend(
        str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=500_000_000
    )

    assert result["total_micros"] == 100_000_000, "the seat price, not the token value"
    assert result["at_api_rates_micros"] == 500_000_000


def test_the_saving_is_the_difference(tenant):
    seat(tenant)

    result = spend.actual_spend(
        str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=500_000_000
    )

    assert result["saved_micros"] == 400_000_000


def test_an_underused_seat_reports_a_loss_not_a_saving(tenant):
    """A seat nobody uses is worth reclaiming, and clamping would hide it."""
    seat(tenant)

    result = spend.actual_spend(
        str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=5_000_000
    )

    assert result["saved_micros"] < 0


def test_metered_spend_is_added_because_it_is_real_money(tenant):
    seat(tenant)

    result = spend.actual_spend(
        str(tenant.pk), START, END, metered_micros=7_000_000, seat_covered_micros=0
    )

    assert result["total_micros"] == 107_000_000


def test_a_plan_with_no_price_is_flagged_rather_than_counted_as_free(tenant):
    """A missing seat cost would inflate the saving instead of admitting doubt."""
    seat(tenant, plan="enterprise")

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["complete"] is False
    assert result["unpriced_plans"] == ["enterprise"]


def test_a_tenant_rate_beats_the_published_default(tenant):
    """A negotiated price is a fact about what they pay, not a worse guess."""
    seat(tenant)
    SeatPrice.objects.create(
        tenant=tenant,
        provider="anthropic",
        plan="max",
        usd_micros_per_month=60_000_000,
        valid_from=date(2025, 1, 1),
        source="negotiated",
    )

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["subscription_micros"] == 60_000_000


def test_a_metered_developer_is_not_counted_as_a_seat(tenant):
    seat(tenant, mode="metered", plan="")

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["seats"] == 0
    assert result["subscription_micros"] == 0


def test_a_short_window_still_costs_the_whole_month(tenant):
    """The money is gone the moment the month starts.

    Looking at three days of August does not make the seat cost three days'
    worth; a tenth of a seat price appears on no statement.
    """
    seat(tenant)

    result = spend.actual_spend(
        str(tenant.pk),
        date(2026, 8, 1),
        date(2026, 8, 3),
        metered_micros=0,
        seat_covered_micros=0,
    )

    assert result["subscription_micros"] == 100_000_000


def test_a_window_spanning_two_months_costs_two_months(tenant):
    seat(tenant)

    result = spend.actual_spend(
        str(tenant.pk),
        date(2026, 8, 20),
        date(2026, 9, 2),
        metered_micros=0,
        seat_covered_micros=0,
    )

    assert result["subscription_micros"] == 200_000_000


def test_two_seats_on_one_plan_both_count(tenant):
    seat(tenant)
    seat(tenant)

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["seats"] == 2
    assert result["subscription_micros"] == 200_000_000


def test_a_seat_is_not_billed_for_months_before_we_knew_it_existed(tenant):
    """A rolling window straddles two months; the earlier one is unmeasured.

    Charging it would bill for a July we never saw, and would inflate every
    total the first time someone widened the date range.
    """
    seat(tenant, since=timezone.make_aware(datetime(2026, 8, 17, 12, 0)))

    result = spend.actual_spend(
        str(tenant.pk),
        date(2026, 7, 20),
        date(2026, 8, 18),
        metered_micros=0,
        seat_covered_micros=0,
    )

    assert result["subscription_micros"] == 100_000_000, "August only"


def test_a_seat_observed_earlier_is_billed_for_both_months(tenant):
    seat(tenant, since=timezone.make_aware(datetime(2026, 7, 1, 12, 0)))

    result = spend.actual_spend(
        str(tenant.pk),
        date(2026, 7, 20),
        date(2026, 8, 18),
        metered_micros=0,
        seat_covered_micros=0,
    )

    assert result["subscription_micros"] == 200_000_000


def test_a_seat_first_seen_after_the_window_costs_nothing_in_it(tenant):
    seat(tenant, since=timezone.make_aware(datetime(2026, 9, 1, 12, 0)))

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["subscription_micros"] == 0


def test_another_tenants_negotiated_rate_does_not_leak(tenant):
    """A negotiated seat price is one customer's contract, not a market rate.

    The query that reads SeatPrice once had no tenant filter, so a single
    customer with a discount silently repriced every other customer on that
    plan -- wrong money on the page a CFO reads, and a leak, because the
    discounted rate is recoverable from the arithmetic. Every existing test
    here uses one tenant, which is exactly why none of them caught it.
    """
    seat(tenant)
    globex = Tenant.objects.create(slug="globex", name="Globex")
    SeatPrice.objects.create(
        tenant=globex,
        provider="anthropic",
        plan="max",
        usd_micros_per_month=60_000_000,
        valid_from=date(2025, 1, 1),
        source="globex negotiated",
    )

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["subscription_micros"] == 100_000_000, "Globex's rate reached Acme"


def test_the_newest_rate_wins_not_the_oldest(tenant):
    """A repriced plan bills at the new price from the day it changes.

    The winner used to be decided by overwriting as rows were scanned, so the
    last row processed won -- which was the oldest. A plan repriced upward
    would have been billed forever at the rate it launched with.
    """
    seat(tenant)
    SeatPrice.objects.create(
        tenant=tenant,
        provider="anthropic",
        plan="max",
        usd_micros_per_month=100_000_000,
        valid_from=date(2025, 1, 1),
        source="original",
    )
    SeatPrice.objects.create(
        tenant=tenant,
        provider="anthropic",
        plan="max",
        usd_micros_per_month=150_000_000,
        valid_from=date(2026, 6, 1),
        source="repriced",
    )

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["subscription_micros"] == 150_000_000


def test_a_rate_that_expired_before_the_window_is_ignored(tenant):
    """An expired override must fall through to the default, not win on recency."""
    seat(tenant)
    SeatPrice.objects.create(
        tenant=tenant,
        provider="anthropic",
        plan="max",
        usd_micros_per_month=60_000_000,
        valid_from=date(2025, 1, 1),
        valid_to=date(2026, 1, 1),
        source="lapsed contract",
    )

    result = spend.actual_spend(str(tenant.pk), START, END, metered_micros=0, seat_covered_micros=0)

    assert result["subscription_micros"] == 100_000_000
