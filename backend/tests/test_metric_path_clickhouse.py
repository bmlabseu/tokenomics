"""The metric path, against a real ClickHouse.

This file exists because its absence hid three bugs at once. Claude Code 2.1.234
emits no `claude_code.api_request` log event -- only metrics -- so `metric_raw`
is the only path a current install actually produces, and it had no
ClickHouse-level coverage of any kind. `enrich_metric` was unit-tested; the
materialised view that turns those points into facts was not tested at all.

What lived in that gap:

  * cumulative points summed as if they were deltas, worth up to ~1,800x on a
    long session;
  * `request_uid` collisions between points differing only by label, which
    double-counted the FOCUS export and silently dropped rows from the
    attribution view;
  * `requests` counted per metric point rather than per request, inflating every
    request figure four- or five-fold.

Each produced a plausible number and no error, which is the only reason all
three survived review.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from analytics.tasks import rebuild
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

METRIC_COLUMNS = harness.METRIC_COLUMNS

# Derived from today rather than reusing the harness's fixed T0.
#
# `metric_raw` carries `TTL toDateTime(ts) + INTERVAL 90 DAY`, and the shared
# T0 is now well past that, so rows inserted at it are evicted immediately.
# `fact_api_request` keeps its copy because the materialised view fires at
# insert time -- which means a test written against T0 would read facts fine,
# find metric_raw empty, and quietly assert nothing about the raw table. Anchor
# to today and it cannot rot.
T0 = datetime.combine(date.today(), time(10, 0))
DAY = T0.date()

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant


def facts(ch, tenant: str) -> list[dict]:
    return ch.rows(
        f"SELECT * FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} ORDER BY ts, input_tokens, output_tokens",
        tenant_id=tenant,
    )


# ---------------------------------------------------------------------------
# The view does its job at all
# ---------------------------------------------------------------------------


def test_a_token_metric_becomes_a_fact(ch, tenant):
    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "s1", T0, token_type="input", tokens=700)],
        METRIC_COLUMNS,
    )

    rows = facts(ch, tenant)

    assert len(rows) == 1
    assert rows[0]["input_tokens"] == 700
    assert rows[0]["output_tokens"] == 0


def test_each_token_type_lands_in_its_own_column(ch, tenant):
    """One point carries one type; the fact row keeps the event path's shape."""
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0, token_type="input", tokens=700),
            ch.metric(tenant, "s1", T0, token_type="output", tokens=300),
            ch.metric(tenant, "s1", T0, token_type="cache_read", tokens=90),
            ch.metric(tenant, "s1", T0, token_type="cache_creation", tokens=40),
        ],
        METRIC_COLUMNS,
    )

    totals = ch.rows(
        f"SELECT sum(input_tokens) AS i, sum(output_tokens) AS o, "  # noqa: S608
        f"sum(cache_read_tokens) AS r, sum(cache_creation_tokens) AS c "
        f"FROM {ch.database}.fact_api_request WHERE tenant_id = {{tenant_id:String}}",
        tenant_id=tenant,
    )[0]

    assert totals == {"i": 700, "o": 300, "r": 90, "c": 40}


def test_only_the_two_usage_metrics_are_turned_into_facts(ch, tenant):
    """Claude Code exports session counts and active time as well."""
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0, metric_name="claude_code.token.usage", tokens=100),
            ch.metric(tenant, "s1", T0, metric_name="claude_code.session.count", tokens=0),
            ch.metric(tenant, "s1", T0, metric_name="claude_code.active_time.total", tokens=0),
        ],
        METRIC_COLUMNS,
    )

    assert len(facts(ch, tenant)) == 1


# ---------------------------------------------------------------------------
# Bug 1: cumulative temporality
# ---------------------------------------------------------------------------


def test_a_cumulative_point_is_not_turned_into_a_fact(ch, tenant):
    """A cumulative point restates a running total; summing it is a different sum.

    `is_delta` had been written to metric_raw since the first migration and read
    by nothing. A developer setting
    OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=cumulative -- a documented
    OTel variable, and the default preference for several SDKs -- re-reports the
    session total on every export.
    """
    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "s1", T0, tokens=500, is_delta=False)],
        METRIC_COLUMNS,
    )

    assert facts(ch, tenant) == []


def test_a_cumulative_stream_does_not_accumulate_into_the_total(ch, tenant):
    """The shape of the overstatement, not just the flag.

    Six exports of a growing running total would have summed to 2,100 tokens
    for a session that used 600. Over a real session length the multiple is
    n(n+1)/2 -- roughly 1,800x at sixty exports.
    """
    running = [100, 200, 300, 400, 500, 600]
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0 + timedelta(seconds=30 * i), tokens=total, is_delta=False)
            for i, total in enumerate(running)
        ],
        METRIC_COLUMNS,
    )

    total = ch.rows(
        f"SELECT sum(input_tokens) AS t FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["t"]

    assert total == 0, "cumulative points were summed; the figure would be 2100, not 600"


def test_delta_and_cumulative_in_one_stream_keeps_only_the_deltas(ch, tenant):
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0, tokens=100, is_delta=True),
            ch.metric(tenant, "s1", T0 + timedelta(seconds=1), tokens=999, is_delta=False),
            ch.metric(tenant, "s1", T0 + timedelta(seconds=2), tokens=50, is_delta=True),
        ],
        METRIC_COLUMNS,
    )

    total = ch.rows(
        f"SELECT sum(input_tokens) AS t FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["t"]

    assert total == 150


# ---------------------------------------------------------------------------
# Bug 2: request_uid collisions
# ---------------------------------------------------------------------------


def test_two_points_differing_only_by_query_source_get_distinct_identities(ch, tenant):
    """The exact collision that was shipping.

    Claude Code labels token usage `main` or `auxiliary`. Both points of one
    export share a timestamp, model and token type, so a key built from those
    alone gave them the same identity -- and the FOCUS view joins on it.
    """
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0, tokens=100, query_source="main"),
            ch.metric(tenant, "s1", T0, tokens=40, query_source="auxiliary"),
        ],
        METRIC_COLUMNS,
    )

    rows = facts(ch, tenant)

    assert len(rows) == 2
    assert len({row["request_uid"] for row in rows}) == 2, "both points share one request_uid"


def test_two_points_differing_only_by_an_attribute_get_distinct_identities(ch, tenant):
    """The key is the whole sorted attribute map, so a new label discriminates.

    Naming query_source explicitly would have fixed the case we knew about and
    left the next vendor label to reintroduce it silently.
    """
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0, tokens=100, attributes={"effort": "low"}),
            ch.metric(tenant, "s1", T0, tokens=100, attributes={"effort": "high"}),
        ],
        METRIC_COLUMNS,
    )

    rows = facts(ch, tenant)

    assert len(rows) == 2
    assert len({row["request_uid"] for row in rows}) == 2


def test_the_identity_is_stable_across_a_replay(ch, tenant):
    """Determinism was never the problem and must not be lost fixing the key.

    The writer is at-least-once, so a reconciliation that re-reads the queue
    inserts the same point again. A random id would double a day's spend.
    """
    point = ch.metric(tenant, "s1", T0, tokens=100, attributes={"effort": "low"})
    ch.insert("metric_raw", [point], METRIC_COLUMNS)
    first = facts(ch, tenant)[0]["request_uid"]

    ch.insert("metric_raw", [point], METRIC_COLUMNS)
    uids = {row["request_uid"] for row in facts(ch, tenant)}

    assert uids == {first}, "a replayed point took on a new identity"


def test_an_attribute_map_written_in_another_order_hashes_the_same(ch, tenant):
    """Sorted by key, so map ordering cannot change a row's identity."""
    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "s1", T0, tokens=1, attributes={"a": "1", "b": "2"})],
        METRIC_COLUMNS,
    )
    first = facts(ch, tenant)[0]["request_uid"]

    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "s1", T0, tokens=1, attributes={"b": "2", "a": "1"})],
        METRIC_COLUMNS,
    )

    assert {row["request_uid"] for row in facts(ch, tenant)} == {first}


# ---------------------------------------------------------------------------
# Bug 3: requests counted per metric point
# ---------------------------------------------------------------------------


def test_metric_rows_are_stamped_with_their_origin(ch, tenant):
    """The discriminator everything below depends on."""
    ch.insert("metric_raw", [ch.metric(tenant, "s1", T0, tokens=10)], METRIC_COLUMNS)

    assert facts(ch, tenant)[0]["context_source"] == "metric"


def test_one_request_worth_of_points_is_not_five_requests(ch, tenant):
    """The inflation, measured.

    A single API request emits four token points plus a cost point. Counting
    fact rows made `requests` five times too high and every cost-per-request
    figure five times too low.
    """
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0, token_type=t, tokens=n)
            for t, n in (
                ("input", 700),
                ("output", 300),
                ("cache_read", 90),
                ("cache_creation", 40),
            )
        ]
        + [ch.metric(tenant, "s1", T0, metric_name="claude_code.cost.usage", tokens=0, cost=1200)],
        METRIC_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    requests = ch.rows(
        f"SELECT countMerge(requests) AS n FROM {ch.database}.agg_developer_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["n"]

    assert requests == 0, f"counted {requests} requests for a path that cannot identify one"


def test_the_tokens_still_reach_the_rollup(ch, tenant):
    """Not counting requests must not mean not counting usage.

    An honest zero for a figure the path cannot produce is the point; dropping
    the tokens as well would be a different and much worse bug.
    """
    ch.insert(
        "metric_raw",
        [
            ch.metric(tenant, "s1", T0, token_type="input", tokens=700),
            ch.metric(tenant, "s1", T0, token_type="output", tokens=300),
        ],
        METRIC_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    totals = ch.rows(
        f"SELECT sumMerge(input_tokens) AS i, sumMerge(output_tokens) AS o "  # noqa: S608
        f"FROM {ch.database}.agg_developer_daily WHERE tenant_id = {{tenant_id:String}}",
        tenant_id=tenant,
    )[0]

    assert totals == {"i": 700, "o": 300}


def test_an_event_row_is_still_counted_as_a_request(ch, tenant):
    """The guard must not pass by counting nothing at all."""
    ch.insert(
        "event_raw",
        [harness.Harness.event(ch, tenant, "s2", T0, input_tokens=10, output_tokens=5)],
        harness.EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    requests = ch.rows(
        f"SELECT countMerge(requests) AS n FROM {ch.database}.agg_developer_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["n"]

    assert requests == 1


# ---------------------------------------------------------------------------
# The reconciliation that ties the path together
# ---------------------------------------------------------------------------


def test_metric_derived_tokens_reconcile_from_raw_to_rollup(ch, tenant):
    """End to end: what went in, through two hops, is what comes out."""
    points = [
        ch.metric(tenant, f"s{i}", T0 + timedelta(minutes=i), token_type="input", tokens=100 + i)
        for i in range(5)
    ]
    ch.insert("metric_raw", points, METRIC_COLUMNS)
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    raw = ch.rows(
        f"SELECT sum(tokens) AS t FROM {ch.database}.metric_raw "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND token_type = 'input' AND is_delta",
        tenant_id=tenant,
    )[0]["t"]
    fact = ch.rows(
        f"SELECT sum(input_tokens) AS t FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["t"]
    rolled = ch.rows(
        f"SELECT sumMerge(input_tokens) AS t FROM {ch.database}.agg_developer_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["t"]

    assert raw == fact == rolled == sum(100 + i for i in range(5))


# ---------------------------------------------------------------------------
# Restating the pre-migration rows
# ---------------------------------------------------------------------------
#
# Everything above tests the fix going forward. These test the other half:
# fact rows inserted before migration 0018 carry `context_source=''`
# regardless of which path produced them, so a deployment that had been
# running would stay wrong even after the code was fixed. `restate_metric_origin`
# tells the two origins apart by an exact join -- the event path's
# `request_uid` is `event_raw.event_uid` verbatim -- not a heuristic on
# `duration_ms`, which happens to work on this data but is not a proof.


def test_a_pre_migration_metric_row_is_stamped(ch, tenant):
    """The shape of every row this was written for.

    Built by inserting normally through the fixed pipeline -- which correctly
    stamps `context_source='metric'` -- then blanking that one column, which is
    exactly what a fact row looked like before migration 0018. Constructing a
    full 36-column row by hand would be fragile and would drift the moment the
    schema changes; going through the real insert path cannot drift, because it
    is the same path production uses.
    """
    from analytics.restate import restate_metric_origin

    ch.insert("metric_raw", [ch.metric(tenant, "s1", T0, tokens=700)], METRIC_COLUMNS)
    ch.client.command(
        f"ALTER TABLE {ch.database}.fact_api_request UPDATE context_source = '' "
        "WHERE tenant_id = {tenant_id:String}",
        parameters={"tenant_id": tenant},
        settings={"mutations_sync": 1},
    )
    assert facts(ch, tenant)[0]["context_source"] == "", "setup did not blank the origin"

    matched = restate_metric_origin(database=ch.database)

    assert matched == 1
    assert facts(ch, tenant)[0]["context_source"] == "metric"


def test_a_pre_migration_event_row_is_left_alone(ch, tenant):
    """The row this must not touch.

    An event-path fact row also has `context_source=''` before the migration,
    and it is a real request -- restating it would create the opposite bug,
    undercounting requests instead of overcounting them.
    """
    from analytics.restate import restate_metric_origin

    ch.insert("event_raw", [ch.event(tenant, "s1", T0)], harness.EVENT_COLUMNS)

    matched = restate_metric_origin(database=ch.database)

    assert matched == 0
    assert facts(ch, tenant)[0]["context_source"] == ""


def test_a_mix_is_split_correctly(ch, tenant):
    """The realistic case: a deployment with both paths represented."""
    from analytics.restate import restate_metric_origin

    ch.insert("event_raw", [ch.event(tenant, "real-request", T0)], harness.EVENT_COLUMNS)
    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "metric-only", T0 + timedelta(minutes=1), tokens=50)],
        METRIC_COLUMNS,
    )
    # metric_raw stamps its own row correctly going forward; only the
    # event-path row here predates the migration and needs no correction.

    matched = restate_metric_origin(database=ch.database)

    origins = {row["session_id"]: row["context_source"] for row in facts(ch, tenant)}
    assert origins["real-request"] == ""
    assert origins["metric-only"] == "metric"
    assert matched == 0, "the metric row already stamped itself; nothing was left to restate"


def test_running_it_twice_matches_nothing_the_second_time(ch, tenant):
    """Idempotent, so it is safe to run again if anyone is ever unsure it ran."""
    from analytics.restate import restate_metric_origin

    ch.insert(
        "metric_raw",
        [ch.metric(tenant, "s1", T0, tokens=10)],
        METRIC_COLUMNS,
    )
    ch.client.command(
        f"ALTER TABLE {ch.database}.fact_api_request UPDATE context_source = '' "
        "WHERE tenant_id = {tenant_id:String}",
        parameters={"tenant_id": tenant},
        settings={"mutations_sync": 1},
    )
    assert facts(ch, tenant)[0]["context_source"] == ""

    first = restate_metric_origin(database=ch.database)
    second = restate_metric_origin(database=ch.database)

    assert first == 1
    assert second == 0


def test_the_restated_request_count_reaches_the_rollup(ch, tenant):
    """The point of the whole exercise: the number on the dashboard changes.

    Simulates a deployment that ran before 0018: a metric-derived fact row with
    a pre-migration blank origin, rolled up with the old (wrong) logic that
    counted it as a request, then corrected.
    """
    from analytics.restate import restate_metric_origin

    ch.insert("metric_raw", [ch.metric(tenant, "s1", T0, tokens=700)], METRIC_COLUMNS)
    ch.client.command(
        f"ALTER TABLE {ch.database}.fact_api_request UPDATE context_source = '' "
        "WHERE tenant_id = {tenant_id:String}",
        parameters={"tenant_id": tenant},
        settings={"mutations_sync": 1},
    )

    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    before = ch.rows(
        f"SELECT countMerge(requests) AS n FROM {ch.database}.agg_developer_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["n"]

    restate_metric_origin(database=ch.database)
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    after = ch.rows(
        f"SELECT countMerge(requests) AS n FROM {ch.database}.agg_developer_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]["n"]

    assert before == 1, "unrestated, the metric row still counted as a request"
    assert after == 0, "restated, it correctly does not"
