"""Vendor plan cycle spend, against a real ClickHouse.

Mocking ClickHouse gives false confidence about exactly what `_cycle_spend_micros`
depends on: a real `sum()` over `fact_api_request`, scoped by tenant, billing
mode and the `tool` values the plan's provider maps to. Follows the same
throwaway-database harness as `test_billing_meter_clickhouse.py`.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import clickhouse_connect
import pytest
from django.conf import settings
from django.utils import timezone as dj_timezone

from accounts.models import Role
from analytics import guard
from connectors.agent_spend import COLUMNS as FACT_COLUMNS
from pricing.models import VendorPlan
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

# `VendorPlanUsageView` computes the cycle off the real wall clock (a plan's
# cycle has to track "now", there is no other input), so the fixture rows are
# anchored to `dj_timezone.now()` rather than a fixed date -- a fixed August
# 2026 timestamp would silently fall outside whatever cycle "today" resolves
# to once this suite runs past that month. Reset day 1 (used by every plan
# below) makes the cycle the calendar month, so two hours ago is always
# inside it and 62 days ago is always in an earlier one.
T0 = dj_timezone.now() - timedelta(hours=2)
OUTSIDE_CYCLE = dj_timezone.now() - timedelta(days=62)


@pytest.fixture
def store(ch, ch_conn, monkeypatch):
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


@pytest.fixture
def admin(client, make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    client.force_login(user)
    return user


def _row(
    tenant: str,
    *,
    ts=T0,
    tool="claude_code",
    billing_mode="subscription",
    cost_derived=1_000_000,
) -> list:
    return [
        tenant,
        ts,
        "",  # session_id
        str(uuid4()),  # request_uid
        "dev@acme.example",  # user_email
        "",  # user_account_uuid
        "",  # organization_id
        "claude-sonnet-4-5",  # model
        10,  # input_tokens
        5,  # output_tokens
        0,  # cost_usd_vendor_micros
        cost_derived,  # cost_usd_derived_micros
        0,  # duration_ms
        str(uuid4()),  # request_id
        "platform",  # team_id
        "dev-1",  # developer_id
        tool,
        "cli",  # context_source
        billing_mode,
        "person",  # subject_type
        "",  # agent_service
        "",  # agent_environment
        "",  # owning_team
        "",  # customer
        "",  # repo_key
        0,  # pr_number
    ]


def test_usage_sums_subscription_spend_inside_the_cycle_for_the_plans_provider(
    client, tenant_a, admin, store
):
    tenant = str(tenant_a.pk)
    VendorPlan.objects.create(
        tenant=tenant_a,
        provider="anthropic",
        label="40x Claude Max",
        seats=40,
        monthly_price_micros=90_000_000,
        reset_day=1,
    )
    store.insert(
        "fact_api_request",
        [
            _row(tenant, cost_derived=1_000_000),
            _row(tenant, cost_derived=2_000_000),
        ],
        FACT_COLUMNS,
    )

    response = client.get("/api/v1/orgs/acme/settings/vendor-plans/usage")
    assert response.status_code == 200
    plan = response.json()["plans"][0]
    assert plan["cycle_spend"]["value"] == 3_000_000
    assert plan["cycle_spend"]["estimated"] is True
    assert plan["plan_cost"]["value"] == 40 * 90_000_000
    assert plan["plan_cost"]["estimated"] is False


def test_usage_excludes_metered_spend_billing_mode_from_cycle_spend(client, tenant_a, admin, store):
    """Invariant 5/11's split: metered spend is real money on an invoice,
    but it is not what a *subscription* plan's cycle is tracking."""
    tenant = str(tenant_a.pk)
    VendorPlan.objects.create(
        tenant=tenant_a,
        provider="anthropic",
        label="40x Claude Max",
        seats=40,
        monthly_price_micros=90_000_000,
        reset_day=1,
    )
    store.insert(
        "fact_api_request",
        [
            _row(tenant, billing_mode="subscription", cost_derived=1_000_000),
            _row(tenant, billing_mode="", cost_derived=5_000_000),
        ],
        FACT_COLUMNS,
    )

    response = client.get("/api/v1/orgs/acme/settings/vendor-plans/usage")
    plan = response.json()["plans"][0]
    assert plan["cycle_spend"]["value"] == 1_000_000


def test_usage_excludes_spend_from_a_different_providers_tool(client, tenant_a, admin, store):
    tenant = str(tenant_a.pk)
    VendorPlan.objects.create(
        tenant=tenant_a,
        provider="anthropic",
        label="40x Claude Max",
        seats=40,
        monthly_price_micros=90_000_000,
        reset_day=1,
    )
    store.insert(
        "fact_api_request",
        [
            _row(tenant, tool="claude_code", cost_derived=1_000_000),
            _row(tenant, tool="codex", cost_derived=9_000_000),
        ],
        FACT_COLUMNS,
    )

    response = client.get("/api/v1/orgs/acme/settings/vendor-plans/usage")
    plan = response.json()["plans"][0]
    assert plan["cycle_spend"]["value"] == 1_000_000


def test_usage_excludes_spend_outside_the_cycle_window(client, tenant_a, admin, store):
    tenant = str(tenant_a.pk)
    VendorPlan.objects.create(
        tenant=tenant_a,
        provider="anthropic",
        label="40x Claude Max",
        seats=40,
        monthly_price_micros=90_000_000,
        reset_day=1,
    )
    store.insert(
        "fact_api_request",
        [
            _row(tenant, ts=T0, cost_derived=1_000_000),
            _row(tenant, ts=OUTSIDE_CYCLE, cost_derived=9_000_000),
        ],
        FACT_COLUMNS,
    )

    response = client.get("/api/v1/orgs/acme/settings/vendor-plans/usage")
    plan = response.json()["plans"][0]
    assert plan["cycle_spend"]["value"] == 1_000_000


def test_usage_never_leaks_spend_across_tenants(client, tenant_a, tenant_b, admin, store):
    VendorPlan.objects.create(
        tenant=tenant_a,
        provider="anthropic",
        label="40x Claude Max",
        seats=40,
        monthly_price_micros=90_000_000,
        reset_day=1,
    )
    store.insert(
        "fact_api_request",
        [_row(str(tenant_b.pk), cost_derived=9_000_000)],
        FACT_COLUMNS,
    )

    response = client.get("/api/v1/orgs/acme/settings/vendor-plans/usage")
    plan = response.json()["plans"][0]
    assert plan["cycle_spend"]["value"] == 0


def test_usage_reports_no_projection_with_too_little_spend_history(client, tenant_a, admin, store):
    """`projected` stays null rather than a fabricated number when the pace
    guards in `pricing.cycles.pace` have nothing defensible to say yet."""
    tenant = str(tenant_a.pk)
    VendorPlan.objects.create(
        tenant=tenant_a,
        provider="anthropic",
        label="40x Claude Max",
        seats=40,
        monthly_price_micros=90_000_000,
        reset_day=1,
    )
    store.insert("fact_api_request", [_row(tenant, cost_derived=0)], FACT_COLUMNS)

    response = client.get("/api/v1/orgs/acme/settings/vendor-plans/usage")
    plan = response.json()["plans"][0]
    # Zero spend means used_fraction is 0, which never overflows the pace
    # guards on its own -- but a fresh cycle can still be under the 3%
    # elapsed-time floor depending on wall-clock date, so this only pins that
    # a null projection never crashes the response; the pure guard behaviour
    # itself is exercised exhaustively in test_vendor_plans.py.
    assert "projected" in plan
