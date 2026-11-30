"""Production-agent spend lands in ClickHouse and stays out of the person side.

Follows the `tests.test_analytics_clickhouse` harness rather than mocking
ClickHouse -- this is exactly the kind of thing mocking gives false confidence
about: whether a materialised view's WHERE clause actually keeps two subject
types apart.
"""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from django.utils import timezone

from analytics.tasks import rebuild
from connectors.agent_spend import COLUMNS as AGENT_COLUMNS
from connectors.agent_spend import mirror_agent_spend
from connectors.litellm import AgentSpendRow
from tenants.models import Tenant
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

T0 = datetime(2026, 3, 1, 10, 0)


def _agent_row(tenant: str, *, service="svc-a", model="agent-model", request_id=None) -> list:
    return [
        tenant,
        T0,
        "",  # session_id
        str(uuid4()),  # request_uid
        "",  # user_email
        "",  # user_account_uuid
        "",  # organization_id
        model,
        10,  # input_tokens
        5,  # output_tokens
        0,  # cost_usd_vendor_micros
        999,  # cost_usd_derived_micros
        0,  # duration_ms
        request_id or str(uuid4()),  # request_id
        "team-x",  # team_id
        "",  # developer_id
        "litellm",  # tool
        "agent",  # context_source
        "",  # billing_mode
        "agent",  # subject_type
        service,  # agent_service
        "prod",  # agent_environment
        "team-x",  # owning_team
        "acme",  # customer
        "",  # repo_key -- undeclared; clickhouse/migrations/0027_agent_repo_linkage.sql
        0,  # pr_number
    ]


@pytest.fixture
def tenant():
    return uuid4().hex[:12]


def test_agent_rows_never_reach_the_person_rollups(ch, tenant):
    """A row stamped subject_type='agent' must not appear in agg_developer_daily
    or agg_team_daily -- those tables feed /developers and /teams, and the
    person side's privacy floor has no meaning for a declared service name."""
    ch.insert("event_raw", [ch.event(tenant, "s", T0, cost=100)], harness.EVENT_COLUMNS)
    ch.insert("fact_api_request", [_agent_row(tenant)], AGENT_COLUMNS)
    rebuild(ch.client, tenant, T0.date(), T0.date(), database=ch.database)

    dev_models = ch.rows(
        f"SELECT model, countMerge(requests) AS n FROM {ch.database}.agg_developer_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} GROUP BY model",
        tenant_id=tenant,
    )
    team_models = ch.rows(
        f"SELECT model, countMerge(requests) AS n FROM {ch.database}.agg_team_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} GROUP BY model",
        tenant_id=tenant,
    )

    assert "agent-model" not in {row["model"] for row in dev_models}
    assert "agent-model" not in {row["model"] for row in team_models}
    # The person row is unaffected by the agent row landing beside it.
    assert sum(row["n"] for row in dev_models) == 1
    assert sum(row["n"] for row in team_models) == 1


def test_person_rows_never_reach_the_agent_rollup(ch, tenant):
    ch.insert("event_raw", [ch.event(tenant, "s", T0, cost=100)], harness.EVENT_COLUMNS)
    ch.insert("fact_api_request", [_agent_row(tenant)], AGENT_COLUMNS)
    rebuild(ch.client, tenant, T0.date(), T0.date(), database=ch.database)

    agent_rows = ch.rows(
        f"SELECT agent_service, countMerge(requests) AS n FROM {ch.database}.agg_agent_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} GROUP BY agent_service",
        tenant_id=tenant,
    )

    assert [row["agent_service"] for row in agent_rows] == ["svc-a"]
    assert agent_rows[0]["n"] == 1


def test_agent_spend_daily_sums_to_the_agent_facts(ch, tenant):
    """Invariant: sum(agg_agent_daily) == sum(agent-subject fact rows)."""
    rows = [_agent_row(tenant, request_id=f"req-{i}") for i in range(3)]
    ch.insert("fact_api_request", rows, AGENT_COLUMNS)
    rebuild(ch.client, tenant, T0.date(), T0.date(), database=ch.database)

    fact_total = ch.rows(
        f"SELECT sum(cost_usd_derived_micros) AS total FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND subject_type = 'agent'",
        tenant_id=tenant,
    )[0]["total"]
    rollup_total = ch.rows(
        f"SELECT sumMerge(cost_usd_derived_micros) AS total FROM {ch.database}.agg_agent_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["total"]

    assert fact_total == 999 * 3
    assert rollup_total == fact_total


@pytest.mark.django_db
def test_mirror_agent_spend_is_idempotent(ch):
    """Re-running the mirror must never double-insert an already-mirrored row."""
    tenant_obj = Tenant.objects.create(slug=f"t{uuid4().hex[:8]}", name="Acme")
    tenant_id = str(tenant_obj.pk)
    AgentSpendRow.objects.create(
        tenant=tenant_obj,
        request_id="req-idem-1",
        subject_id="svc-a",
        service="svc-a",
        environment="prod",
        team_external_id="team-x",
        customer="acme",
        model="agent-model",
        prompt_tokens=10,
        completion_tokens=5,
        cost_usd_derived_micros=999,
        started_at=timezone.now(),
    )

    first = mirror_agent_spend(ch=ch.client, database=ch.database)
    second = mirror_agent_spend(ch=ch.client, database=ch.database)

    assert first == 1
    assert second == 0

    landed = ch.rows(
        f"SELECT count() AS n FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND subject_type = 'agent'",
        tenant_id=tenant_id,
    )[0]["n"]
    assert landed == 1
