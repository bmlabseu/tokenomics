"""Facts are not Claude Code only.

`enrich.tool_of` has understood codex, cursor, opencode, copilot and gemini_cli
for as long as `fact_api_request.tool` has existed. Until 0019 both producers of
that table matched a literal `claude_code.` name, so every other agent was
decoded, stamped with its tool and then dropped at the fact boundary -- raw rows
present, every dashboard reading zero.

These pin the widened filter, and in particular the two properties that make it
safe: an agent nobody has heard of is labelled rather than discarded, and an
event that is not a request is still not a request.
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

EVENT_COLUMNS = [*harness.EVENT_COLUMNS, "tool"]
METRIC_COLUMNS = harness.METRIC_COLUMNS

# Anchored to today for the same reason the metric-path suite is: metric_raw
# carries a 90-day TTL and the harness's fixed T0 is long past it.
T0 = datetime.combine(date.today(), time(11, 0))

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant


def event(ch, tenant, session, *, agent, **kwargs) -> list:
    """One api_request as `enrich` would have written it for `agent`."""
    row = ch.event(tenant, session, T0, event_name=f"{agent}.api_request", **kwargs)
    return [*row, agent]


def facts(ch, tenant: str) -> list[dict]:
    return ch.rows(
        f"SELECT * FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} ORDER BY tool",
        tenant_id=tenant,
    )


def test_a_non_claude_agent_reaches_the_facts(ch, tenant):
    ch.insert("event_raw", [event(ch, tenant, "s1", agent="cursor")], EVENT_COLUMNS)

    rows = facts(ch, tenant)

    assert len(rows) == 1
    assert rows[0]["tool"] == "cursor"


def test_every_agent_the_decoder_knows_lands_and_keeps_its_name(ch, tenant):
    agents = [
        "claude_code",
        "codex",
        "copilot",
        "cursor",
        "gemini_cli",
        "opencode",
        "dsh",
        "reasonix",
        "kimi_cli",
        "goose",
    ]
    ch.insert(
        "event_raw",
        [event(ch, tenant, f"s-{name}", agent=name) for name in agents],
        EVENT_COLUMNS,
    )

    assert [row["tool"] for row in facts(ch, tenant)] == sorted(agents)


def test_an_agent_nobody_has_heard_of_is_labelled_not_dropped(ch, tenant):
    """The reason the filter matches a suffix rather than a list of six.

    A customer's in-house agent is exactly the case a known-agents list drops in
    silence. Landing it as 'unknown' leaves a row someone can find and name.
    """
    ch.insert(
        "event_raw",
        [event(ch, tenant, "s1", agent="acme_review_bot", cost=4_200)],
        EVENT_COLUMNS,
    )

    rows = facts(ch, tenant)

    assert len(rows) == 1
    assert rows[0]["cost_usd_derived_micros"] == 4_200


def test_the_cost_of_a_non_claude_agent_is_summed_not_ignored(ch, tenant):
    ch.insert(
        "event_raw",
        [
            event(ch, tenant, "s1", agent="claude_code", cost=1_000),
            event(ch, tenant, "s2", agent="opencode", cost=250),
            event(ch, tenant, "s3", agent="acme_migrator", cost=90),
        ],
        EVENT_COLUMNS,
    )

    total = sum(row["cost_usd_derived_micros"] for row in facts(ch, tenant))

    assert total == 1_340


def test_an_event_that_is_not_a_request_is_still_not_a_request(ch, tenant):
    """The suffix must not be read as "anything from an agent"."""
    ch.insert(
        "event_raw",
        [
            [*ch.event(tenant, "s1", T0, event_name="cursor.tool_result"), "cursor"],
            [*ch.event(tenant, "s2", T0, event_name="cursor.session_start"), "cursor"],
        ],
        EVENT_COLUMNS,
    )

    assert facts(ch, tenant) == []


def test_a_tool_decision_from_another_agent_reaches_the_facts(ch, tenant):
    ch.insert(
        "event_raw",
        [
            [
                *ch.event(
                    tenant,
                    "s1",
                    T0,
                    event_name="cursor.tool_decision",
                    attributes={"tool_name": "Edit", "decision": "accept"},
                ),
                "cursor",
            ]
        ],
        EVENT_COLUMNS,
    )

    rows = ch.rows(
        f"SELECT tool, tool_name, decision FROM {ch.database}.fact_tool_decision "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )

    assert rows == [{"tool": "cursor", "tool_name": "Edit", "decision": "accept"}]


def test_a_tool_result_from_another_agent_reaches_the_facts(ch, tenant):
    """The bug 0019 fixed for cost and acceptance was still live here.

    mv_tool_result was not on 0019's list of widened views: it still matched
    the literal `claude_code.tool_result` name, so every other agent's tool
    duration and success rate silently read zero. Migration 0021 fixes it the
    same way -- endsWith, not a name list -- and this pins it.
    """
    ch.insert(
        "event_raw",
        [
            [
                *ch.event(
                    tenant,
                    "s1",
                    T0,
                    event_name="dsh.tool_result",
                    attributes={"tool_name": "bash", "success": "true", "duration_ms": "120"},
                ),
                "dsh",
            ],
            [
                *ch.event(
                    tenant,
                    "s2",
                    T0,
                    event_name="codex.tool_result",
                    attributes={"tool_name": "edit", "success": "true", "duration_ms": "80"},
                ),
                "codex",
            ],
        ],
        EVENT_COLUMNS,
    )

    rows = ch.rows(
        f"SELECT session_id, tool_name, duration_ms FROM {ch.database}.fact_tool_result "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} ORDER BY session_id",
        tenant_id=tenant,
    )

    assert rows == [
        {"session_id": "s1", "tool_name": "bash", "duration_ms": 120},
        {"session_id": "s2", "tool_name": "edit", "duration_ms": 80},
    ]


def test_a_non_claude_token_metric_becomes_a_fact(ch, tenant):
    ch.insert(
        "metric_raw",
        [
            ch.metric(
                tenant,
                "s1",
                T0,
                metric_name="cursor.token.usage",
                tool="cursor",
                token_type="output",
                tokens=640,
            )
        ],
        METRIC_COLUMNS,
    )

    rows = facts(ch, tenant)

    assert len(rows) == 1
    assert rows[0]["tool"] == "cursor"
    assert rows[0]["output_tokens"] == 640


def test_an_unrelated_metric_is_still_ignored(ch, tenant):
    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "s1", T0, metric_name="cursor.session.count", tool="cursor")],
        METRIC_COLUMNS,
    )

    assert facts(ch, tenant) == []
