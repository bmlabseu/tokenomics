"""A developer's plan over time.

`Developer.billing_mode` records only what is true now, so a mid-month upgrade
would bill every earlier month at today's plan. Dated rows fix that the same
way team enrollment does: the row in force at a moment is the answer for that
moment, and nothing rewrites the past.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
from django.utils import timezone

from identity.plan_history import correct, current, months_in_force, plan_at, record
from tenants.models import Developer, DeveloperPlan, Tenant

pytestmark = pytest.mark.django_db


def at(year: int, month: int, day: int) -> datetime:
    return timezone.make_aware(datetime(year, month, day, 12, 0))


@pytest.fixture
def developer(db):
    tenant = Tenant.objects.create(slug="acme", name="Acme")
    return Developer.objects.create(tenant=tenant, display_name="Dev")


def test_recording_a_plan_opens_a_period(developer):
    assert record(developer, billing_mode="subscription", plan="pro", effective_from=at(2026, 6, 1))

    row = current(str(developer.pk))
    assert row.plan == "pro"
    assert row.valid_to is None


def test_recording_the_same_plan_again_changes_nothing(developer):
    """A daily sync re-reads the same plan; opening a row a day would multiply
    a month's seat cost by however many times we looked."""
    record(developer, billing_mode="subscription", plan="pro", effective_from=at(2026, 6, 1))

    assert not record(developer, billing_mode="subscription", plan="pro")
    assert DeveloperPlan.objects.filter(developer=developer).count() == 1


def test_a_switch_closes_the_old_period_and_opens_a_new_one(developer):
    record(developer, billing_mode="subscription", plan="pro", effective_from=at(2026, 6, 1))
    record(developer, billing_mode="subscription", plan="max_5x", effective_from=at(2026, 8, 20))

    rows = list(DeveloperPlan.objects.filter(developer=developer).order_by("valid_from"))
    assert [r.plan for r in rows] == ["pro", "max_5x"]
    assert rows[0].valid_to == rows[1].valid_from, "no gap and no overlap"


def test_the_past_keeps_the_plan_it_was_on(developer):
    """The whole point: an upgrade must not restate earlier months."""
    record(developer, billing_mode="subscription", plan="pro", effective_from=at(2026, 6, 1))
    record(developer, billing_mode="subscription", plan="max_5x", effective_from=at(2026, 8, 20))

    assert plan_at(str(developer.pk), at(2026, 7, 1)).plan == "pro"
    assert plan_at(str(developer.pk), at(2026, 8, 25)).plan == "max_5x"


def test_nothing_is_in_force_before_the_first_record(developer):
    record(developer, billing_mode="subscription", plan="pro", effective_from=at(2026, 6, 1))

    assert plan_at(str(developer.pk), at(2026, 1, 1)) is None


def test_a_mid_month_switch_bills_both_plans_for_that_month(developer):
    """Both were paid: the old month was already charged, the new one starts."""
    record(developer, billing_mode="subscription", plan="pro", effective_from=at(2026, 8, 1))
    record(developer, billing_mode="subscription", plan="max_5x", effective_from=at(2026, 8, 20))

    counts = months_in_force(str(developer.pk), date(2026, 8, 1), date(2026, 8, 31))

    assert counts == {"pro": 1, "max_5x": 1}


def test_a_correction_amends_rather_than_billing_twice(developer):
    """Relabelling `max` as `max_5x` changes nothing about what was paid.

    A switch and a correction look identical in the data and mean opposite
    things, so the caller says which -- there is no way to infer it.
    """
    record(developer, billing_mode="subscription", plan="max", effective_from=at(2026, 8, 1))

    correct(developer, billing_mode="subscription", plan="max_5x")

    rows = list(DeveloperPlan.objects.filter(developer=developer))
    assert len(rows) == 1, "a relabelling must not invent a second seat charge"
    assert rows[0].plan == "max_5x"
    assert months_in_force(str(developer.pk), date(2026, 8, 1), date(2026, 8, 31)) == {"max_5x": 1}


def test_a_metered_period_is_not_a_seat(developer):
    record(developer, billing_mode="metered", plan="", effective_from=at(2026, 8, 1))

    assert months_in_force(str(developer.pk), date(2026, 8, 1), date(2026, 8, 31)) == {}


def test_only_one_period_can_be_open(developer):
    """Two open rows would make "the plan now" depend on row order."""
    from django.db.utils import IntegrityError

    record(developer, billing_mode="subscription", plan="pro", effective_from=at(2026, 6, 1))

    with pytest.raises(IntegrityError):
        DeveloperPlan.objects.create(
            tenant=developer.tenant,
            developer=developer,
            billing_mode="subscription",
            plan="max_5x",
            valid_from=at(2026, 7, 1),
        )
