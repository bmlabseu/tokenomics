"""Attribution, against a real ClickHouse.

Mocking it gives false confidence about exactly the things that break: FINAL,
ASOF joins and AggregateFunction states. Every test here runs the shipped
migrations into a throwaway database and asserts on numbers the server produced.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

import clickhouse_connect
import pytest

from analytics.ch_migrations import Runner, load
from analytics.tasks import rebuild

pytestmark = pytest.mark.clickhouse

T0 = datetime(2026, 3, 1, 10, 0)
REPO = "github.com/acme/app"

EVENT_COLUMNS = [
    "tenant_id",
    "ts",
    "event_name",
    "session_id",
    "user_email",
    "developer_id",
    "team_id",
    "cost_usd_derived_micros",
    "attributes",
]
INTERVAL_COLUMNS = [
    "tenant_id",
    "session_id",
    "seq",
    "repo_key",
    "branch",
    "valid_from",
    "valid_to",
]
LINK_COLUMNS = [
    "tenant_id",
    "session_id",
    "pr_number",
    "repo_key",
    "method",
    "confidence",
    "window_start",
    "window_end",
]

# The metric path, which is the only one a current Claude Code install produces:
# 2.1.234 emits no `claude_code.api_request` log event at all, just metrics.
METRIC_COLUMNS = [
    "tenant_id",
    "ts",
    "metric_name",
    "value",
    "is_delta",
    "session_id",
    "user_email",
    "team_id",
    "attributes",
    "resource",
    "developer_id",
    "tool",
    "tool_version",
    "model",
    "token_type",
    "tokens",
    "query_source",
    "billing_mode",
    "cost_usd_derived_micros",
    "cost_usd_vendor_micros",
]


def _reachable(env: dict) -> bool:
    try:
        clickhouse_connect.get_client(**env, database="default").command("SELECT 1")
    except Exception:
        return False
    return True


@pytest.fixture(scope="session")
def ch_conn():
    """Connection kwargs for a real server: the compose one, or a container."""
    env = {
        "host": os.environ.get("CLICKHOUSE_HOST", "localhost"),
        "port": int(os.environ.get("CLICKHOUSE_PORT", "8123")),
        "username": os.environ.get("CLICKHOUSE_USER", "tokenomics"),
        "password": os.environ.get("CLICKHOUSE_PASSWORD", "tokenomics"),
    }
    if _reachable(env):
        yield env
        return

    try:
        from testcontainers.clickhouse import ClickHouseContainer

        container = ClickHouseContainer("clickhouse/clickhouse-server:24.8-alpine")
        container.start()
    except Exception as exc:  # no server and no container runtime
        pytest.skip(f"These tests need a real ClickHouse ({exc})")

    try:
        yield {
            "host": container.get_container_host_ip(),
            "port": int(container.get_exposed_port(8123)),
            "username": container.username,
            "password": container.password,
        }
    finally:
        container.stop()


@pytest.fixture(scope="session")
def ch_server(ch_conn):
    return clickhouse_connect.get_client(**ch_conn, database="default")


@dataclass
class Harness:
    client: object
    database: str

    def insert(self, table: str, rows: list[list], columns: list[str]) -> None:
        self.client.insert(table, rows, column_names=columns, database=self.database)

    def rows(self, sql: str, **params) -> list[dict]:
        # These run the shipped SQL directly, so they bypass `TenantQuery` and
        # the parameters it injects. Defaulted rather than required: a test
        # about model mix should not have to know that some other query
        # suppresses objecting developers, and one that does care passes its
        # own list.
        params.setdefault("withheld", [])
        return list(self.client.query(sql, parameters=params).named_results())

    def event(self, tenant, session, ts, **kwargs) -> list:
        attributes = {
            "model": kwargs.pop("model", "claude-sonnet-4-5"),
            "input_tokens": str(kwargs.pop("input_tokens", 10)),
            "output_tokens": str(kwargs.pop("output_tokens", 5)),
            **kwargs.pop("attributes", {}),
        }
        return [
            tenant,
            ts,
            kwargs.pop("event_name", "claude_code.api_request"),
            session,
            kwargs.pop("user_email", "dev@example.test"),
            kwargs.pop("developer_id", "dev-1"),
            kwargs.pop("team_id", "platform"),
            kwargs.pop("cost", 0),
            attributes,
        ] + ([kwargs.pop("billing_mode")] if "billing_mode" in kwargs else [])

    def metric(self, tenant, session, ts, **kwargs) -> list:
        """One metric data point, as the writer would insert it.

        Defaults to a delta point, because that is what an untouched Claude Code
        install exports; the cumulative case has to be asked for, which is the
        right way round for the thing that used to be summed by mistake.
        """
        return [
            tenant,
            ts,
            kwargs.pop("metric_name", "claude_code.token.usage"),
            kwargs.pop("value", 0.0),
            kwargs.pop("is_delta", True),
            session,
            kwargs.pop("user_email", "dev@example.test"),
            kwargs.pop("team_id", "platform"),
            kwargs.pop("attributes", {}),
            kwargs.pop("resource", {}),
            kwargs.pop("developer_id", "dev-1"),
            kwargs.pop("tool", "claude_code"),
            kwargs.pop("tool_version", "2.1.234"),
            kwargs.pop("model", "claude-sonnet-4-5"),
            kwargs.pop("token_type", "input"),
            kwargs.pop("tokens", 100),
            kwargs.pop("query_source", "main"),
            kwargs.pop("billing_mode", ""),
            kwargs.pop("cost", 0),
            kwargs.pop("vendor_cost", 0),
        ]

    def attributed(self, tenant: str) -> list[dict]:
        return self.rows(
            f"SELECT * FROM {self.database}.v_request_attributed(tenant_id = {{tenant_id:String}}) "  # noqa: S608
            "WHERE tenant_id = {tenant_id:String} ORDER BY ts",
            tenant_id=tenant,
        )


@pytest.fixture(scope="session")
def ch(ch_conn, ch_server):
    """A throwaway database with the shipped migrations applied to it."""
    database = f"tokenomics_test_{uuid4().hex[:8]}"
    Runner(ch_server, database).run(load())
    try:
        yield Harness(
            client=clickhouse_connect.get_client(**ch_conn, database=database),
            database=database,
        )
    finally:
        ch_server.command(f"DROP DATABASE IF EXISTS {database}")


@pytest.fixture
def tenant():
    # Tests share one database and isolate by tenant, which is also how every
    # query is scoped in production.
    return uuid4().hex[:12]


def test_migrations_are_replayable(ch, ch_server):
    """A second run applies nothing and does not fail."""
    assert Runner(ch_server, ch.database).run(load()) == []


def test_asof_join_places_a_request_on_the_interval_that_was_current(ch, tenant):
    ch.insert(
        "session_interval",
        [
            [tenant, "s", 0, REPO, "main", T0, T0 + timedelta(hours=1)],
            [tenant, "s", 1, REPO, "feature/a", T0 + timedelta(hours=1), T0 + timedelta(hours=2)],
            [tenant, "s", 2, REPO, "main", T0 + timedelta(hours=2), T0 + timedelta(hours=3)],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s", T0 - timedelta(minutes=30)),
            ch.event(tenant, "s", T0 + timedelta(minutes=30)),
            ch.event(tenant, "s", T0 + timedelta(minutes=90)),
            ch.event(tenant, "s", T0 + timedelta(minutes=150)),
        ],
        EVENT_COLUMNS,
    )

    rows = ch.attributed(tenant)

    assert [row["branch"] for row in rows] == ["", "main", "feature/a", "main"]
    # Before the session's first interval there is nothing to place it on, and
    # inventing one would be worse than admitting it.
    assert rows[0]["attribution"] == "unattributed"


def test_branch_switch_splits_cost_between_two_prs(ch, tenant):
    """The correctness claim the whole product rests on.

    One session, two branches, two PRs. The cost must split along the timeline.
    Attributing the session as a whole would bill each PR the full 3000, which
    looks entirely plausible on a dashboard and is wrong.
    """
    switch = T0 + timedelta(hours=1)
    end = T0 + timedelta(hours=2)

    ch.insert(
        "session_interval",
        [
            [tenant, "s", 0, REPO, "feature/a", T0, switch],
            [tenant, "s", 1, REPO, "feature/b", switch, end],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [
            [tenant, "s", 11, REPO, "branch", 0.9, T0, switch],
            [tenant, "s", 12, REPO, "branch", 0.9, switch, end],
        ],
        LINK_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s", T0 + timedelta(minutes=30), cost=1000),
            ch.event(tenant, "s", switch + timedelta(minutes=30), cost=2000),
        ],
        EVENT_COLUMNS,
    )

    rows = ch.attributed(tenant)

    assert len(rows) == 2, "a request must appear once, whatever the join produced"
    assert [(row["pr_number"], row["cost_usd_derived_micros"]) for row in rows] == [
        (11, 1000),
        (12, 2000),
    ]
    assert sum(row["cost_usd_derived_micros"] for row in rows) == 3000
    assert {row["attribution"] for row in rows} == {"branch_inferred"}


def test_the_exact_rung_reaches_a_number(ch, tenant):
    """A commit-matched session must report commit_exact, not branch_inferred."""
    ch.insert(
        "session_interval",
        [[tenant, "s", 0, REPO, "feature/a", T0, T0 + timedelta(hours=2)]],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [[tenant, "s", 21, REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=2)]],
        LINK_COLUMNS,
    )
    ch.insert(
        "event_raw", [ch.event(tenant, "s", T0 + timedelta(minutes=30), cost=700)], EVENT_COLUMNS
    )

    rows = ch.attributed(tenant)

    assert [row["attribution"] for row in rows] == ["commit_exact"]
    assert rows[0]["confidence"] == pytest.approx(1.0)


def test_two_links_covering_one_instant_do_not_double_count(ch, tenant):
    """A session can match one PR by commit and another by branch.

    Both windows can cover the same request. It is one request and one dollar,
    so the stronger rung takes it and the weaker one gets nothing.
    """
    ch.insert(
        "session_interval",
        [[tenant, "s", 0, REPO, "feature/a", T0, T0 + timedelta(hours=2)]],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [
            [tenant, "s", 31, REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=2)],
            [tenant, "s", 32, REPO, "branch", 0.9, T0, T0 + timedelta(hours=1)],
        ],
        LINK_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s", T0 + timedelta(minutes=30), cost=500),
            ch.event(tenant, "s", T0 + timedelta(minutes=90), cost=500),
        ],
        EVENT_COLUMNS,
    )

    rows = ch.attributed(tenant)

    assert len(rows) == 2
    assert {row["pr_number"] for row in rows} == {31}
    assert sum(row["cost_usd_derived_micros"] for row in rows) == 1000


def test_a_session_with_no_git_context_is_unattributed_not_dropped(ch, tenant):
    ch.insert("event_raw", [ch.event(tenant, "orphan", T0, cost=900)], EVENT_COLUMNS)

    rows = ch.attributed(tenant)

    assert [(row["attribution"], row["cost_usd_derived_micros"]) for row in rows] == [
        ("unattributed", 900)
    ]


def test_acceptance_rate_is_not_structurally_one_hundred_percent(ch, tenant):
    """Rejections exist only in tool_decision.

    Deriving acceptance from tool_result cannot see them: a tool_result row is
    written when the tool ran, so every row in it is by definition an accept.
    """
    decisions = [
        ch.event(
            tenant,
            "s",
            T0,
            event_name="claude_code.tool_decision",
            attributes={"tool_name": "Bash", "decision": "accept", "source": "config"},
        ),
        ch.event(
            tenant,
            "s",
            T0,
            event_name="claude_code.tool_decision",
            attributes={"tool_name": "Bash", "decision": "reject", "source": "user_reject"},
        ),
        ch.event(
            tenant,
            "s",
            T0,
            event_name="claude_code.tool_decision",
            attributes={"tool_name": "Bash", "decision": "accept", "source": "config"},
        ),
    ]
    results = [
        ch.event(
            tenant,
            "s",
            T0,
            event_name="claude_code.tool_result",
            attributes={"tool_name": "Bash", "success": "true"},
        )
        for _ in range(2)
    ]
    ch.insert("event_raw", decisions + results, EVENT_COLUMNS)
    # Rollups have one producer now: the scheduled rebuild. Migration 0017
    # dropped the materialised views that used to fill them on insert, because
    # they only fired for some of the rows and froze the rest.
    rebuild(ch.client, tenant, T0.date(), T0.date(), database=ch.database)

    decided = ch.rows(
        f"SELECT tool_name, sumMerge(accepted) AS accepted, sumMerge(rejected) AS rejected "  # noqa: S608
        f"FROM {ch.database}.agg_tool_daily WHERE tenant_id = {{tenant_id:String}} "
        "GROUP BY tool_name",
        tenant_id=tenant,
    )
    assert decided == [{"tool_name": "Bash", "accepted": 2, "rejected": 1}]

    ran = ch.rows(
        f"SELECT countIf(success) AS ok, count() AS total FROM {ch.database}.fact_tool_result "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )
    # The bug this table exists to fix, asserted rather than described.
    assert ran[0]["ok"] == ran[0]["total"]


def test_token_attributes_survive_both_otlp_number_encodings(ch, tenant):
    """OTLP renders a number as int_value or double_value; both must count.

    toUInt64OrZero('1500.0') returns 0, so before 0010 an exporter that chose
    double_value produced a fact row with every token count zero. Nothing
    failed -- the row landed and the rollups summed it -- which is why this
    asserts against the server rather than against the SQL text.
    """
    ch.insert(
        "event_raw",
        [
            ch.event(
                tenant,
                "int-encoded",
                T0,
                attributes={
                    "input_tokens": "1500",
                    "output_tokens": "400",
                    "cache_read_tokens": "12000",
                    "duration_ms": "2500",
                },
            ),
            ch.event(
                tenant,
                "double-encoded",
                T0,
                attributes={
                    "input_tokens": "1500.0",
                    "output_tokens": "400.0",
                    "cache_read_tokens": "12000.0",
                    "duration_ms": "2500.0",
                },
            ),
        ],
        EVENT_COLUMNS,
    )

    rows = {
        r["session_id"]: r
        for r in ch.rows(
            f"SELECT session_id, input_tokens, output_tokens, cache_read_tokens, duration_ms "  # noqa: S608
            f"FROM {ch.database}.fact_api_request "
            "WHERE tenant_id = {tenant_id:String}",
            tenant_id=tenant,
        )
    }

    assert rows["double-encoded"]["input_tokens"] == 1500, "double_value was dropped"
    assert rows["double-encoded"]["cache_read_tokens"] == 12000
    assert rows["double-encoded"]["duration_ms"] == 2500
    assert rows["int-encoded"] == rows["double-encoded"] | {"session_id": "int-encoded"}


def test_vendor_cost_survives_both_encodings(ch, tenant):
    """cost_usd_micros is the reconciliation input; a silent zero hides drift."""
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "v-int", T0, attributes={"cost_usd_micros": "42100"}),
            ch.event(tenant, "v-double", T0, attributes={"cost_usd_micros": "42100.0"}),
        ],
        EVENT_COLUMNS,
    )

    vendor = {
        r["session_id"]: r["cost_usd_vendor_micros"]
        for r in ch.rows(
            f"SELECT session_id, cost_usd_vendor_micros FROM {ch.database}.fact_api_request "  # noqa: S608
            "WHERE tenant_id = {tenant_id:String}",
            tenant_id=tenant,
        )
    }
    assert vendor == {"v-int": 42100, "v-double": 42100}


def test_seat_covered_spend_is_split_out_not_folded_in(ch, tenant):
    """A subscription seat already paid for its tokens.

    Folding that into the headline cost produces an org total that reconciles
    against no invoice; dropping it makes "is this seat being used" impossible
    to answer. So it is counted in its own column, and the two must sum back to
    the facts.
    """
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "metered", T0, cost=1000, billing_mode=""),
            ch.event(tenant, "on-a-seat", T0, cost=4000, billing_mode="subscription"),
        ],
        [*EVENT_COLUMNS, "billing_mode"],
    )
    rebuild(ch.client, tenant, T0.date(), T0.date(), database=ch.database)

    row = ch.rows(
        f"SELECT sumMerge(cost_usd_derived_micros) AS metered, "  # noqa: S608
        f"sumMerge(cost_subscription_micros) AS seat "
        f"FROM {ch.database}.agg_developer_daily "
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]

    assert row["metered"] == 1000, "seat usage must not inflate metered spend"
    assert row["seat"] == 4000, "seat usage must still be counted"
    assert row["metered"] + row["seat"] == 5000, "the two must reconcile to the facts"


def test_restatement_fills_unknowns_and_leaves_known_modes_alone(ch, tenant):
    """Discovery is retroactive; a change is not.

    Telemetry is installed before the Admin API connector is authorised, so the
    earliest rows are always stamped unknown and would stay that way forever.
    Filling them in is required. Overwriting a mode we already recorded is not:
    that would let this quarter's plan silently restate last quarter's closed
    numbers.
    """
    from analytics import restate

    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "before-connector", T0, cost=1000, billing_mode=""),
            ch.event(tenant, "already-known", T0, cost=4000, billing_mode="metered"),
        ],
        [*EVENT_COLUMNS, "billing_mode"],
    )

    matched = restate.restate_developer(tenant, "dev-1", "subscription", database=ch.database)

    assert matched == 1, "only the unknown row is eligible"

    modes = {
        r["session_id"]: r["billing_mode"]
        for r in ch.rows(
            f"SELECT session_id, billing_mode FROM {ch.database}.fact_api_request "  # noqa: S608
            "WHERE tenant_id = {tenant_id:String}",
            tenant_id=tenant,
        )
    }
    assert modes["before-connector"] == "subscription", "the unknown was filled in"
    assert modes["already-known"] == "metered", "a recorded mode must survive"
