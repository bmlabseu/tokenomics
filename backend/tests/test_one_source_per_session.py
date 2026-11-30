"""One request, one charge: a session counted from both paths is counted once.

Claude Code now exports a request twice: as a `claude_code.api_request` log
event and as `token.usage`/`cost.usage` metric deltas. Both land in
`fact_api_request` (`context_source` '' and 'metric'). Summing the table counted
every such request about twice, on every page, while each path on its own
reconciled perfectly -- the demo seed only ever wrote events, so nothing failed.

The rule `v_fact_billable` enforces: a session with any event-path fact is
counted from its events only; a session that never sent an event (an install
whose version emits metrics alone) is counted from its metrics.
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from analytics.tasks import rebuild
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

T0 = datetime.combine(date.today(), time(10, 0))
DAY = T0.date()

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant


def both_paths(ch, tenant: str, session: str) -> None:
    """One request as the event path reports it, and again as metric deltas."""
    ch.insert(
        "event_raw",
        [harness.Harness.event(ch, tenant, session, T0, input_tokens=700, output_tokens=300)],
        harness.EVENT_COLUMNS,
    )
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, session, T0, token_type="input", tokens=700),
            ch.metric(tenant, session, T0, token_type="output", tokens=300),
        ],
        harness.METRIC_COLUMNS,
    )


def metrics_only(ch, tenant: str, session: str, tokens: int) -> None:
    ch.insert(
        "metric_raw",
        [ch.metric(tenant, session, T0, token_type="input", tokens=tokens)],
        harness.METRIC_COLUMNS,
    )


def billable_tokens(ch, tenant: str) -> dict:
    return ch.rows(
        "SELECT sum(input_tokens) AS i, sum(output_tokens) AS o "  # noqa: S608
        f"FROM {ch.database}.v_fact_billable(tenant_id = {{tenant_id:String}})",
        tenant_id=tenant,
    )[0]


def rollup_tokens(ch, tenant: str) -> dict:
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return ch.rows(
        "SELECT sumMerge(input_tokens) AS i, sumMerge(output_tokens) AS o "  # noqa: S608
        f"FROM {ch.database}.agg_developer_daily WHERE tenant_id = {{tenant_id:String}}",
        tenant_id=tenant,
    )[0]


def test_a_request_reported_by_both_paths_is_counted_once(ch, tenant):
    both_paths(ch, tenant, "both")

    assert billable_tokens(ch, tenant) == {"i": 700, "o": 300}


def test_the_developer_rollup_counts_it_once_too(ch, tenant):
    both_paths(ch, tenant, "both")

    assert rollup_tokens(ch, tenant) == {"i": 700, "o": 300}


def test_a_session_that_only_sent_metrics_is_still_counted(ch, tenant):
    """The fallback the metric path exists for must survive the de-duplication."""
    both_paths(ch, tenant, "both")
    metrics_only(ch, tenant, "metrics-only", tokens=50)

    assert billable_tokens(ch, tenant) == {"i": 750, "o": 300}


def test_another_tenants_events_never_suppress_this_tenants_metrics(ch, tenant):
    """Session ids are client-generated; the precedence check is per tenant."""
    other = f"{tenant}-other"
    both_paths(ch, tenant, "shared-session-id")
    metrics_only(ch, other, "shared-session-id", tokens=40)

    assert billable_tokens(ch, other) == {"i": 40, "o": 0}


def test_the_attribution_view_applies_the_same_rule(ch, tenant):
    both_paths(ch, tenant, "both")

    totals = ch.rows(
        "SELECT sum(input_tokens) AS i, sum(output_tokens) AS o "  # noqa: S608
        f"FROM {ch.database}.v_request_attributed(tenant_id = {{tenant_id:String}})",
        tenant_id=tenant,
    )[0]

    assert totals == {"i": 700, "o": 300}


def test_the_kept_event_rows_inherit_the_sessions_identity(ch, tenant):
    """Events carry no email; the dropped metric rows did. Who spent it must survive."""
    ch.insert(
        "event_raw",
        [harness.Harness.event(ch, tenant, "s", T0, user_email="", input_tokens=700)],
        harness.EVENT_COLUMNS,
    )
    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "s", T0, token_type="input", tokens=700, user_email="me@acme.test")],
        harness.METRIC_COLUMNS,
    )

    rows = ch.rows(
        "SELECT user_email, sum(input_tokens) AS i "  # noqa: S608
        f"FROM {ch.database}.v_fact_billable(tenant_id = {{tenant_id:String}}) "
        "GROUP BY user_email",
        tenant_id=tenant,
    )

    assert rows == [{"user_email": "me@acme.test", "i": 700}]
