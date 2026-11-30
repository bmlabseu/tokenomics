"""Which seats earned their money.

`actual_spend` has always been able to say whether the seats paid for
themselves across an organisation. The seat worth reclaiming is precisely the
one that figure hides: inside a single number, a heavy user's surplus cancels a
colleague's untouched seat, and the total comes out healthy while somebody is
paying for nothing.

Two claims here are load-bearing beyond the arithmetic. Idle never nets across
people, or the list would hide what it exists to surface. And a developer who
has exercised an objection right keeps their seat in the total and loses their
row -- money that vanished instead would stop the organisation's own invoice
reconciling as a side effect of one person exercising a right.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from accounts.models import Role
from analytics import spend
from pricing.models import SeatPrice
from tenants.models import Developer, DeveloperPlan

pytestmark = pytest.mark.django_db

START = date(2026, 3, 1)
END = date(2026, 3, 31)

SEATS_URL = "/api/v1/orgs/acme/seats"

PRO = 20_000_000  # $20/month in micros
MAX = 100_000_000


@pytest.fixture
def priced(db):
    for plan, rate in (("pro", PRO), ("max", MAX)):
        SeatPrice.objects.create(plan=plan, usd_micros_per_month=rate, valid_from=date(2020, 1, 1))


def seated(tenant, name, plan="pro", *, excluded=False) -> Developer:
    developer = Developer.objects.create(
        tenant=tenant,
        display_name=name,
        billing_mode="subscription",
        billing_plan=plan,
        excluded_from_reporting=excluded,
    )
    DeveloperPlan.objects.create(
        tenant=tenant,
        developer=developer,
        billing_mode="subscription",
        plan=plan,
        source="vendor",
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
    )
    return developer


def ledger(tenant, **at_api_rates):
    """`at_api_rates` keyed by display name, for readability at the call site."""
    by_id = {
        str(developer.pk): at_api_rates[developer.display_name]
        for developer in Developer.objects.filter(tenant=tenant)
        if developer.display_name in at_api_rates
    }
    return spend.seat_ledger(str(tenant.pk), START, END, by_id)


# --- the arithmetic ---------------------------------------------------------


def test_a_seat_that_returned_less_than_it_cost_is_idle(tenant_a, priced):
    seated(tenant_a, "Ada")

    result = ledger(tenant_a, Ada=5_000_000)

    assert result.seats[0].idle_micros == PRO - 5_000_000
    assert result.seats[0].verdict == "idle"


def test_a_seat_that_earned_its_money_is_not_idle(tenant_a, priced):
    seated(tenant_a, "Grace")

    result = ledger(tenant_a, Grace=PRO * 3)

    assert result.seats[0].idle_micros == 0
    assert result.seats[0].verdict == "earning"


def test_one_heavy_user_does_not_cancel_a_colleagues_unused_seat(tenant_a, priced):
    """The whole reason this exists. Netted, these two look healthy."""
    seated(tenant_a, "Ada")
    seated(tenant_a, "Grace")

    result = ledger(tenant_a, Ada=0, Grace=PRO * 10)

    assert result.idle_micros == PRO, "Ada's untouched seat must survive Grace's surplus"


def test_the_most_idle_seat_comes_first(tenant_a, priced):
    """The list exists to be acted on from the top."""
    seated(tenant_a, "Ada")
    seated(tenant_a, "Grace", plan="max")

    result = ledger(tenant_a, Ada=0, Grace=0)

    assert [seat.display_name for seat in result.seats] == ["Grace", "Ada"]


def test_a_plan_with_no_price_is_unpriced_and_not_idle(tenant_a):
    """Reporting a seat as wasted when what we lack is its price is a wrong
    number dressed as a finding."""
    seated(tenant_a, "Ada", plan="enterprise")

    result = ledger(tenant_a, Ada=0)

    assert result.seats[0].verdict == "unpriced"
    assert result.seats[0].idle_micros == 0
    assert result.unpriced_plans == ("enterprise",)


def test_a_metered_developer_has_no_seat_row(tenant_a, priced):
    """A zero-cost row would invite the reader to count them as a seat."""
    Developer.objects.create(tenant=tenant_a, display_name="Contractor", billing_mode="api")

    assert ledger(tenant_a).seats == ()


def test_a_negotiated_rate_beats_the_published_one(tenant_a, priced):
    SeatPrice.objects.create(
        tenant=tenant_a, plan="pro", usd_micros_per_month=1_000_000, valid_from=date(2020, 1, 1)
    )
    seated(tenant_a, "Ada")

    result = ledger(tenant_a, Ada=0)

    assert result.seats[0].seat_micros == 1_000_000


# --- objection rights -------------------------------------------------------


def test_an_objecting_developer_gets_no_row(tenant_a, priced):
    seated(tenant_a, "Ada", excluded=True)

    result = ledger(tenant_a, Ada=0)

    assert result.seats == ()
    assert result.withheld_seats == 1


def test_their_seat_still_counts_in_the_total(tenant_a, priced):
    """Retained in aggregate, never surfaced individually. Money that vanished
    would stop the invoice reconciling because somebody exercised a right."""
    seated(tenant_a, "Ada", excluded=True)

    assert ledger(tenant_a, Ada=0).idle_micros == PRO


def test_the_withheld_count_explains_the_gap(tenant_a, priced):
    """Rows that do not sum to the total have to say why, or they read as a bug."""
    seated(tenant_a, "Ada", excluded=True)
    seated(tenant_a, "Grace")

    result = ledger(tenant_a, Ada=0, Grace=0)

    assert len(result.seats) == 1
    assert result.withheld_seats == 1
    assert result.idle_micros == PRO * 2


# --- the endpoint -----------------------------------------------------------


@pytest.fixture(autouse=True)
def no_fact_store(monkeypatch):
    """These assert on policy, not on ClickHouse.

    The seat-covered figure is the one input that comes from the fact store, so
    stubbing it keeps the endpoint tests about what they are actually claiming:
    who is shown a row, and what a suppressed response still says.
    """
    from analytics import queries

    monkeypatch.setattr(queries, "seat_covered_by_developer", lambda window: {})


@pytest.fixture
def owner(client, make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    client.force_login(user)
    return user


def get_seats(client):
    return client.get(f"{SEATS_URL}?start={START}&end={END}").json()


def test_the_endpoint_lists_seats_for_an_individual_policy(client, tenant_a, owner, priced):
    tenant_a.policy.reporting_granularity = "individual"
    tenant_a.policy.save(update_fields=["reporting_granularity"])
    seated(tenant_a, "Ada")

    body = get_seats(client)

    assert body["granularity"] == "individual"
    assert body["results"][0]["display_name"] == "Ada"
    assert body["results"][0]["verdict"] == "idle"


def test_a_team_only_policy_still_learns_the_idle_total(client, tenant_a, owner, priced):
    """It names nobody, it reconciles against the invoice, and the tenant on
    team-only reporting is the one most entitled to know it."""
    seated(tenant_a, "Ada")

    body = get_seats(client)

    assert body["suppressed"] is True
    assert body["results"] == []
    assert body["idle_micros"] == PRO
    assert body["seat_count"] == 1


def test_the_suppressed_response_says_why(client, tenant_a, owner, priced):
    """An empty list would read as "no seats", which is a different claim."""
    seated(tenant_a, "Ada")

    assert get_seats(client)["reason"] == "individual_reporting_disabled"
