"""The stats-strip panel: turns, steps, LLM/tool timing, tokens, context.

`analytics.sessions.session_panel` reads two aggregates (migration 0022) that
are fed by materialised views over `event_raw`, merged at query time through
`TenantQuery` -- never `clickhouse_connect` directly, and never trusting
insertion order, because several writer replicas can see the same session's
events in any order.
"""

from __future__ import annotations

import inspect
from datetime import date, datetime, time, timedelta
from random import Random
from time import sleep

import clickhouse_connect
import pytest

from analytics import guard, sessions
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

EVENT_COLUMNS = [*harness.EVENT_COLUMNS, "tool"]

# Anchored to today for the same reason the multi-agent suite is: event_raw
# carries a 90-day TTL and the harness's fixed T0 is long past it.
T0 = datetime.combine(date.today(), time(9, 0))

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant


@pytest.fixture(autouse=True)
def guarded(ch, ch_conn, monkeypatch):
    """Point TenantQuery's one read client at the throwaway database.

    `session_panel` goes through `analytics.guard.TenantQuery`, which builds
    its client from Django settings by default -- the production database, not
    this test's disposable one. Every test in this file needs the swap, so it
    is autouse rather than threaded through each signature.
    """
    client = clickhouse_connect.get_client(**ch_conn, database=ch.database)
    monkeypatch.setattr(guard, "_client", client)
    return client


def event(ch, tenant, session, ts, *, tool, event_name, attributes=None, **kwargs) -> list:
    row = ch.event(
        tenant,
        session,
        ts,
        event_name=f"{tool}.{event_name}",
        attributes=attributes or {},
        **kwargs,
    )
    return [*row, tool]


def test_a_dsh_session_computes_llm_tool_and_context_metrics(ch, tenant):
    session = "s-dsh"
    rows = [
        event(
            ch, tenant, session, T0, tool="dsh", event_name="turn_start", attributes={"turn": "1"}
        ),
        event(
            ch,
            tenant,
            session,
            T0,
            tool="dsh",
            event_name="step_start",
            attributes={"turn": "1", "step": "1"},
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=800),
            tool="dsh",
            event_name="first_token",
            attributes={"turn": "1", "step": "1"},
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=900),
            tool="dsh",
            event_name="tool_call",
            attributes={"turn": "1", "step": "1", "call_id": "c1", "tool_name": "bash"},
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=1400),
            tool="dsh",
            event_name="tool_result",
            attributes={"turn": "1", "step": "1", "call_id": "c1", "success": "true"},
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=2000),
            tool="dsh",
            event_name="api_request",
            attributes={
                "turn": "1",
                "step": "1",
                "model": "deepseek-v4-flash",
                "provider": "deepseek",
                "input_tokens": "100",
                "output_tokens": "30",
                "cache_read_tokens": "20",
                "cache_creation_tokens": "0",
            },
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=2050),
            tool="dsh",
            event_name="request_context",
            attributes={
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "context_window": "128000",
            },
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=2100),
            tool="dsh",
            event_name="step_start",
            attributes={"turn": "1", "step": "2"},
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=3000),
            tool="dsh",
            event_name="api_request",
            attributes={
                "turn": "1",
                "step": "2",
                "model": "deepseek-v4-flash",
                "input_tokens": "50",
                "output_tokens": "10",
                "cache_read_tokens": "150",
                "cache_creation_tokens": "0",
            },
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(milliseconds=3100),
            tool="dsh",
            event_name="turn_end",
            attributes={"turn": "1"},
        ),
    ]
    # Several writer replicas can see this session's events in any order; the
    # aggregate states must not care.
    Random(1).shuffle(rows)  # noqa: S311 -- shuffling test fixtures, not cryptography
    ch.insert("event_raw", rows, EVENT_COLUMNS)

    panel = sessions.session_panel(tenant, session)

    assert panel is not None
    assert panel["tool"] == "dsh"
    assert panel["turns"]["value"] == 1
    assert panel["steps"]["value"] == 2
    assert panel["requests"]["value"] == 2

    assert panel["llm_ms"]["value"] == 2000 + 900
    assert panel["llm_ms"]["estimated"] is True

    assert panel["ttft_ms"]["value"] == 800
    assert panel["ttft_ms"]["estimated"] is True

    assert panel["decode_ms"]["value"] == 1200
    assert panel["decode_ms"]["estimated"] is True

    assert panel["tool_ms"]["value"] == 500

    tokens = panel["tokens"]
    assert tokens["uncached_input"]["value"] == 100 + 50
    assert tokens["cache_read"]["value"] == 20 + 150
    assert tokens["cache_write"]["value"] == 0
    assert tokens["output"]["value"] == 30 + 10
    assert tokens["reasoning"]["value"] == 0

    assert panel["context"]["window"]["value"] == 128000
    assert panel["context"]["pressure_tokens"]["value"] == 50 + 150

    timeline = panel["timeline"]
    assert len(timeline) == 2
    step_one = next(entry for entry in timeline if entry["step"] == 1)
    assert step_one["turn"] == 1
    assert step_one["tool_calls"] == [{"name": "bash", "tool_ms": 500, "success": True}]
    step_two = next(entry for entry in timeline if entry["step"] == 2)
    assert step_two["tool_calls"] == []
    assert "ttft_ms" not in step_two


def test_a_claude_code_session_falls_back_to_duration_ms(ch, tenant):
    """No turn/step, no call ids: the flat list, and exact rather than estimated timing."""
    session = "s-cc"
    rows = [
        event(
            ch,
            tenant,
            session,
            T0,
            tool="claude_code",
            event_name="api_request",
            attributes={
                "model": "claude-sonnet-4-5",
                "duration_ms": "1500",
                "input_tokens": "200",
                "output_tokens": "40",
                "cache_read_tokens": "0",
                "cache_creation_tokens": "0",
            },
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(seconds=5),
            tool="claude_code",
            event_name="api_request",
            attributes={
                "model": "claude-sonnet-4-5",
                "duration_ms": "700",
                "input_tokens": "80",
                "output_tokens": "20",
                "cache_read_tokens": "0",
                "cache_creation_tokens": "0",
            },
        ),
        event(
            ch,
            tenant,
            session,
            T0 + timedelta(seconds=6),
            tool="claude_code",
            event_name="tool_result",
            attributes={"tool_name": "Bash", "success": "true", "duration_ms": "300"},
        ),
    ]
    Random(2).shuffle(rows)  # noqa: S311 -- shuffling test fixtures, not cryptography
    ch.insert("event_raw", rows, EVENT_COLUMNS)

    panel = sessions.session_panel(tenant, session)

    assert panel is not None
    assert panel["llm_ms"]["value"] == 2200
    assert panel["llm_ms"]["estimated"] is False
    assert panel["tool_ms"]["value"] == 300
    assert "ttft_ms" not in panel
    assert "decode_ms" not in panel
    assert "context" not in panel

    assert len(panel["timeline"]) == 2
    assert {entry["llm_ms"] for entry in panel["timeline"]} == {1500, 700}


def test_a_foreign_tenants_session_is_invisible(ch, tenant):
    session = "s-foreign"
    ch.insert(
        "event_raw",
        [event(ch, tenant, session, T0, tool="claude_code", event_name="api_request")],
        EVENT_COLUMNS,
    )

    other_tenant = tenant[::-1] + "x"

    assert sessions.session_panel(other_tenant, session) is None


def test_an_unknown_session_returns_none_not_an_error(ch, tenant):
    assert sessions.session_panel(tenant, "does-not-exist") is None


def test_session_list_aggregates_two_sessions_newest_ended_first(ch, tenant):
    session_a = "s-list-a"
    session_b = "s-list-b"

    rows = [
        event(
            ch,
            tenant,
            session_a,
            T0,
            tool="claude_code",
            event_name="api_request",
            developer_id="dev-a",
            attributes={"model": "claude-sonnet-4-5", "input_tokens": "100", "output_tokens": "20"},
            cost=1000,
        ),
        event(
            ch,
            tenant,
            session_a,
            T0 + timedelta(seconds=30),
            tool="claude_code",
            event_name="api_request",
            developer_id="dev-a",
            attributes={"model": "claude-sonnet-4-5", "input_tokens": "50", "output_tokens": "10"},
            cost=500,
        ),
        # Ends later than session_a, so it sorts first.
        event(
            ch,
            tenant,
            session_b,
            T0 + timedelta(minutes=5),
            tool="claude_code",
            event_name="api_request",
            developer_id="dev-b",
            attributes={"model": "claude-opus-4", "input_tokens": "200", "output_tokens": "40"},
            cost=3000,
        ),
    ]
    ch.insert("event_raw", rows, EVENT_COLUMNS)

    results = sessions.session_list(tenant, since=T0.date(), until=T0.date(), limit=50)

    assert [row["session_id"] for row in results] == [session_b, session_a]

    by_id = {row["session_id"]: row for row in results}

    a = by_id[session_a]
    assert a["developer_id"] == "dev-a"
    assert a["tool"] == "claude_code"
    assert a["models"] == ["claude-sonnet-4-5"]
    assert a["requests"]["value"] == 2
    assert a["tokens_total"]["value"] == 100 + 20 + 50 + 10
    assert a["cost_usd_derived_micros"]["value"] == 1500

    b = by_id[session_b]
    assert b["developer_id"] == "dev-b"
    assert b["requests"]["value"] == 1
    assert b["tokens_total"]["value"] == 200 + 40
    assert b["cost_usd_derived_micros"]["value"] == 3000

    other_tenant = tenant[::-1] + "x"
    assert sessions.session_list(other_tenant, since=T0.date(), until=T0.date()) == []


def test_session_list_filters_by_pr_number(ch, tenant):
    """`session_pr_link` resolves the filter the same way `repo_key` resolves
    against `session_interval`: which sessions this PR was ever linked to,
    not where in time a request falls -- that placement is
    `v_request_attributed`'s job, not this list's."""
    linked, unlinked = "s-linked", "s-unlinked"
    ch.insert(
        "event_raw",
        [
            event(ch, tenant, linked, T0, tool="claude_code", event_name="api_request", cost=100),
            event(ch, tenant, unlinked, T0, tool="claude_code", event_name="api_request", cost=200),
        ],
        EVENT_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [[tenant, linked, 42, harness.REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=1)]],
        harness.LINK_COLUMNS,
    )

    results = sessions.session_list(tenant, pr_number=42, since=T0.date(), until=T0.date())

    assert [row["session_id"] for row in results] == [linked]


def test_session_list_excludes_a_retracted_pr_link(ch, tenant):
    """A tombstone (migration 0023: `deleted = 1`, a newer `updated_at`) must
    stop the session from showing up here, the same way it stops billing the
    PR in `v_request_attributed`."""
    session = "s-retracted"
    ch.insert(
        "event_raw",
        [event(ch, tenant, session, T0, tool="claude_code", event_name="api_request", cost=100)],
        EVENT_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [[tenant, session, 43, harness.REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=1)]],
        harness.LINK_COLUMNS,
    )
    # `updated_at` defaults to real now() on both inserts (the column's own
    # DEFAULT, not anything T0-derived), so the tombstone's version has to be
    # produced *after* the live row's real insert moment to win the
    # ReplacingMergeTree replace -- the same reasoning
    # test_analytics_mirrors.py's own tombstone test gives for its sleep.
    sleep(1.1)
    ch.insert(
        "session_pr_link",
        [[tenant, session, 43, harness.REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=1), 1]],
        [*harness.LINK_COLUMNS, "deleted"],
    )

    results = sessions.session_list(tenant, pr_number=43, since=T0.date(), until=T0.date())

    assert results == []


def test_sessions_module_never_talks_to_clickhouse_directly():
    """CLAUDE.md invariant 2: every analytical query goes through TenantQuery.

    `test_clickhouse_chokepoint` already enforces this for the whole backend;
    this pins it locally too, so a regression in this specific module shows up
    in the file whose job is this panel, not only in the repo-wide sweep.
    """
    source = inspect.getsource(sessions)

    assert "clickhouse_connect" not in source
    assert "TenantQuery" in source
