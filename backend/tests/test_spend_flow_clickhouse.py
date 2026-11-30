"""The spend-flow Sankey, against a real ClickHouse.

Follows `tests.test_analytics_clickhouse`'s harness (rebound fixtures, not
mocked) because the properties worth proving here are exactly the ones a mock
cannot show: that `agg_agent_repo_daily` reconciles to the facts it is built
from, that a repo below the k-anonymity floor actually folds in SQL rather
than in Python, and that a folded Sankey's links still sum to its nodes.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import clickhouse_connect
import pytest
from django.conf import settings

from accounts.models import Role
from analytics import guard
from analytics.queries import Scope, Window, spend_flow
from analytics.tasks import rebuild
from connectors.agent_spend import COLUMNS as AGENT_COLUMNS
from tenants.models import DataPolicy
from tests import test_analytics_clickhouse as harness

# django_db too: spend_flow's Scope path reads Postgres (withheld developers,
# policy) on a cold cache -- a warm local Redis hides it, CI's cold one does not.
pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

EVENT_COLUMNS = harness.EVENT_COLUMNS
INTERVAL_COLUMNS = harness.INTERVAL_COLUMNS
REPO = harness.REPO
T0 = harness.T0
DAY = T0.date()

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant


def _agent_row(
    tenant: str,
    *,
    service: str = "svc-a",
    model: str = "agent-model",
    cost: int = 0,
    repo_key: str = "",
    pr_number: int = 0,
    request_id: str | None = None,
) -> list:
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
        cost,  # cost_usd_derived_micros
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
        repo_key,
        pr_number,
    ]


def _scope(*, individual: bool, min_group_size: int = 1, role: str = Role.OWNER) -> Scope:
    granularity = (
        DataPolicy.Granularity.INDIVIDUAL if individual else DataPolicy.Granularity.TEAM_ONLY
    )
    policy = DataPolicy(reporting_granularity=granularity, min_group_size=min_group_size)
    return Scope(policy=policy, role=role, team_id=None)


@pytest.fixture
def _guard_pointed_at_ch(monkeypatch, ch, ch_conn):
    """`TenantQuery` reads through `analytics.guard`'s process-wide client, so
    `spend_flow` (which calls it) has to be pointed at this test's throwaway
    database the same way `test_rollups.py`'s end-to-end tests are."""
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )


def _cost(nodes: list[dict]) -> int:
    return sum(node["cost_usd_micros"] for node in nodes)


def _link_cost(links: list[dict]) -> int:
    return sum(link["cost_usd_micros"] for link in links)


def _by_id(nodes: list[dict]) -> dict[str, dict]:
    return {node["id"]: node for node in nodes}


def _source_nodes(flow: dict, kind: str) -> list[dict]:
    return [node for node in flow["nodes"] if node["kind"] == kind]


# ---------------------------------------------------------------------------
# agg_agent_repo_daily: the new rollup, reconciled to its own facts.
# ---------------------------------------------------------------------------


def test_agent_repo_daily_sums_to_the_agent_facts(ch, tenant):
    rows = [
        _agent_row(tenant, repo_key="github.com/acme/app", pr_number=7, cost=100),
        _agent_row(tenant, repo_key="github.com/acme/app", pr_number=7, cost=250),
        _agent_row(tenant, repo_key="github.com/acme/other", cost=40),
    ]
    ch.insert("fact_api_request", rows, AGENT_COLUMNS)
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    fact_total = ch.rows(
        f"SELECT sum(cost_usd_derived_micros) AS total FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND subject_type = 'agent'",
        tenant_id=tenant,
    )[0]["total"]
    rollup_total = ch.rows(
        f"SELECT sumMerge(cost_usd_derived_micros) AS total "  # noqa: S608
        f"FROM {ch.database}.agg_agent_repo_daily WHERE tenant_id = {{tenant_id:String}}",
        tenant_id=tenant,
    )[0]["total"]

    assert fact_total == 390
    assert rollup_total == fact_total

    by_pr = {
        (row["repo_key"], row["pr_number"]): row["cost"]
        for row in ch.rows(
            f"SELECT repo_key, pr_number, sumMerge(cost_usd_derived_micros) AS cost "  # noqa: S608
            f"FROM {ch.database}.agg_agent_repo_daily WHERE tenant_id = {{tenant_id:String}} "
            "GROUP BY repo_key, pr_number",
            tenant_id=tenant,
        )
    }
    assert by_pr[("github.com/acme/app", 7)] == 350
    assert by_pr[("github.com/acme/other", 0)] == 40


def test_person_rows_keep_repo_key_and_pr_number_at_their_default(ch, tenant):
    """Person-side repo attribution stays the ASOF join, never this column."""
    ch.insert("event_raw", [ch.event(tenant, "s", T0, cost=100)], EVENT_COLUMNS)
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    row = ch.rows(
        f"SELECT repo_key, pr_number FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND subject_type = 'person'",
        tenant_id=tenant,
    )[0]
    assert row["repo_key"] == ""
    assert row["pr_number"] == 0


# ---------------------------------------------------------------------------
# spend_flow(): agent block.
# ---------------------------------------------------------------------------


def test_agent_service_repo_declares_unallocated_and_pr(ch, tenant, _guard_pointed_at_ch):
    ch.insert(
        "fact_api_request",
        [
            _agent_row(tenant, service="svc-a", repo_key="", cost=500),
            _agent_row(
                tenant, service="svc-a", repo_key="github.com/acme/app", pr_number=9, cost=300
            ),
            _agent_row(tenant, service="svc-a", repo_key="github.com/acme/app", cost=200),
        ],
        AGENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    result = spend_flow(Window(tenant_id=tenant, start=DAY, end=DAY), _scope(individual=True))

    agent = result["agent"]
    assert "suppressed" not in agent["service_repo"]
    nodes = _by_id(agent["service_repo"]["nodes"])
    assert nodes["repo:__unallocated__"]["cost_usd_micros"] == 500
    assert nodes["repo:github.com/acme/app#9"]["cost_usd_micros"] == 300
    assert nodes["repo:github.com/acme/app"]["cost_usd_micros"] == 200
    # Conservation: nothing was dropped or double-counted while rolling links.
    assert _link_cost(agent["service_repo"]["links"]) == 1000
    assert _cost(_source_nodes(agent["service_repo"], "service")) == 1000


def test_agent_service_model_carries_no_suppression_fields(ch, tenant, _guard_pointed_at_ch):
    ch.insert(
        "fact_api_request",
        [_agent_row(tenant, service="svc-a", model="claude-sonnet-4-5", cost=100)],
        AGENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    result = spend_flow(Window(tenant_id=tenant, start=DAY, end=DAY), _scope(individual=False))

    flow = result["agent"]["service_model"]
    assert set(flow.keys()) == {"nodes", "links"}
    assert _link_cost(flow["links"]) == 100


# ---------------------------------------------------------------------------
# spend_flow(): person block.
# ---------------------------------------------------------------------------


@pytest.fixture
def _two_developers_two_repos(ch, tenant):
    ch.insert(
        "session_interval",
        [
            [tenant, "s1", 0, "github.com/acme/app", "main", T0, T0 + timedelta(hours=1)],
            [tenant, "s2", 0, "github.com/acme/other", "main", T0, T0 + timedelta(hours=1)],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s1", T0, cost=1000, developer_id="dev-1", model="claude-sonnet-4-5"),
            ch.event(tenant, "s2", T0, cost=400, developer_id="dev-2", model="claude-opus-4"),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_person_model_repo_and_developer_repo_conserve_cost(
    ch, _two_developers_two_repos, _guard_pointed_at_ch
):
    result = spend_flow(
        Window(tenant_id=_two_developers_two_repos, start=DAY, end=DAY),
        _scope(individual=True),
    )

    person = result["person"]
    assert person["model_repo"]["suppressed"] is False
    assert person["developer_repo"]["suppressed"] is False

    for flow, source_kind in (
        (person["model_repo"], "model"),
        (person["developer_repo"], "developer"),
    ):
        assert _link_cost(flow["links"]) == 1400
        assert _cost(_source_nodes(flow, source_kind)) == 1400
        assert _cost(_source_nodes(flow, "repo")) == 1400

    repo_nodes = {n["id"]: n for n in person["model_repo"]["nodes"] if n["kind"] == "repo"}
    assert repo_nodes["repo:github.com/acme/app"]["cost_usd_micros"] == 1000
    assert repo_nodes["repo:github.com/acme/other"]["cost_usd_micros"] == 400


def test_developer_repo_is_suppressed_under_team_only_policy(
    ch, _two_developers_two_repos, _guard_pointed_at_ch
):
    result = spend_flow(
        Window(tenant_id=_two_developers_two_repos, start=DAY, end=DAY),
        _scope(individual=False, min_group_size=1),
    )

    person = result["person"]
    assert person["developer_repo"]["suppressed"] is True
    assert person["developer_repo"]["nodes"] == []
    assert person["developer_repo"]["links"] == []
    assert person["developer_repo"]["reason"] == "individual_reporting_disabled"
    # The model-level flow is not gated by the same policy.
    assert person["model_repo"]["suppressed"] is False
    assert _link_cost(person["model_repo"]["links"]) == 1400


def test_below_min_group_repo_folds_to_other_in_sql(
    ch, _two_developers_two_repos, _guard_pointed_at_ch
):
    """Both repos here have exactly one developer; a floor of two must fold
    both into `repo:__other__`, computed in SQL (invariant 8) before either
    query function ever sees a per-repo row."""
    result = spend_flow(
        Window(tenant_id=_two_developers_two_repos, start=DAY, end=DAY),
        _scope(individual=False, min_group_size=2),
    )

    model_repo = result["person"]["model_repo"]
    repo_nodes = {n["id"] for n in model_repo["nodes"] if n["kind"] == "repo"}
    assert repo_nodes == {"repo:__other__"}
    assert _link_cost(model_repo["links"]) == 1400


def test_top_eight_repos_fold_the_ninth_into_other(ch, tenant, _guard_pointed_at_ch):
    intervals = []
    events = []
    for i in range(9):
        repo = f"github.com/acme/repo-{i}"
        session = f"s{i}"
        intervals.append([tenant, session, 0, repo, "main", T0, T0 + timedelta(hours=1)])
        # Distinct, deterministically ordered costs so the 9th (smallest) is
        # the one folded away.
        events.append(ch.event(tenant, session, T0, cost=(9 - i) * 100, developer_id="dev-1"))
    ch.insert("session_interval", intervals, INTERVAL_COLUMNS)
    ch.insert("event_raw", events, EVENT_COLUMNS)
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    result = spend_flow(Window(tenant_id=tenant, start=DAY, end=DAY), _scope(individual=True))

    model_repo = result["person"]["model_repo"]
    repo_nodes = {n["id"]: n for n in model_repo["nodes"] if n["kind"] == "repo"}
    assert len(repo_nodes) == 9  # 8 kept + __other__
    assert "repo:__other__" in repo_nodes
    # The smallest of the nine (cost 100) is the one that got folded.
    assert repo_nodes["repo:__other__"]["cost_usd_micros"] == 100
    assert _link_cost(model_repo["links"]) == sum((9 - i) * 100 for i in range(9))
