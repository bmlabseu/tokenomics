"""Per-tenant retention, enforced where a table TTL cannot reach.

ClickHouse TTL is a property of the table, not of a row's tenant. The TTLs in
`clickhouse/migrations/` are therefore a ceiling every tenant shares, and a
customer who agreed to keep raw events for thirty days rather than ninety needs
their rows removed earlier than the table would remove them. That is the whole
of what this does: a daily `ALTER TABLE ... DELETE` per tenant whose policy is
shorter than the ceiling, exactly as `0001_initial.sql` says it will be.

Three things it deliberately is not.

**It never extends.** A policy asking for 365 days of raw events cannot be
honoured by deleting less, because the table TTL removes the rows at 90 whatever
we do. So the API refuses the number instead of storing a promise the storage
layer will not keep -- see `MAX_DAYS` and the validation that reads it. A
retention figure shown in the product has to be the one the data actually obeys,
or it is worse than showing none.

**It deletes nothing at the defaults.** Every policy default equals its table's
ceiling, and a table is only touched when the policy is strictly shorter. So
switching this job on changes nothing anywhere until somebody deliberately
shortens a number. For a job whose whole job is destroying data, "inert until
asked" is the only safe resting state.

**It does not cover the tables with no TTL.** `session_interval`,
`session_pr_link`, `branch_pr` and the closed-period tables are mirrors of
Postgres rows or audit records, and deleting the copy while the original
survives would produce a retention claim that is true in one store and false in
the other. Retention for those belongs with the Postgres side, and is not built.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Retained:
    """One tenant-scoped table, and the policy field that governs it."""

    table: str
    # The column retention is measured against.
    column: str
    # ClickHouse type of that column, so the cutoff binds as the right type.
    # A Date column compared against a DateTime silently casts and the boundary
    # moves by up to a day, which is the kind of wrong nobody notices.
    column_type: str
    # The table's own TTL, in days. The policy can go below this and never above.
    ceiling_days: int
    # The `DataPolicy` field that decides.
    policy_field: str


# Must agree with the TTLs in clickhouse/migrations/. They are two statements of
# the same fact in two languages that never meet, so `test_retention` reads the
# SQL and asserts every row below matches -- the same guard normalize_repo_key
# has, and for the same reason: a disagreement here is silent, and it is silent
# in the direction of keeping data longer than a customer was told.
RETAINED: tuple[Retained, ...] = (
    # The audit trail and the reprocessing source. Everything else can be
    # rebuilt from these, which is why they are the shortest-lived.
    Retained("event_raw", "ts", "DateTime", 90, "raw_event_retention_days"),
    Retained("metric_raw", "ts", "DateTime", 90, "raw_event_retention_days"),
    # One row per request, carrying a developer identity. The finest grain at
    # which the product holds personal data, and governed separately from the
    # raw stream because it is what the dashboards actually read.
    Retained("fact_api_request", "ts", "DateTime", 400, "fact_retention_days"),
    Retained("fact_tool_result", "ts", "DateTime", 400, "fact_retention_days"),
    Retained("fact_tool_decision", "ts", "DateTime", 400, "fact_retention_days"),
    # Aggregates. No request survives in them, but a small group can still be a
    # person, which is why they are governed rather than kept forever.
    Retained("agg_developer_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_team_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_tool_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_pr_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_repo_daily", "day", "Date", 1095, "rollup_retention_days"),
    # Agents are not people (docs/subject-model.md), but their rollup still
    # follows the tenant's retention setting so one number governs disk use.
    Retained("agg_agent_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_agent_repo_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_coverage_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_repo_developer_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_pr_developer_daily", "day", "Date", 1095, "rollup_retention_days"),
    Retained("agg_ingest_hourly", "hour", "DateTime", 400, "rollup_retention_days"),
    # No developer identity survives per row -- see the 0029 migration's own
    # note on why this table carries no developer_id -- so it groups with
    # the aggregates rather than with fact_api_request's personal grain, the
    # same way agg_ingest_hourly's 400-day exception already sits alongside
    # the 1095-day rollups under this same field.
    Retained("quota_snapshot", "captured_at", "DateTime", 400, "rollup_retention_days"),
)

# The longest each policy field may be set to: the shortest ceiling among the
# tables it governs. Anything above it would be a number the storage layer
# quietly overrides.
MAX_DAYS: dict[str, int] = {
    field: min(entry.ceiling_days for entry in RETAINED if entry.policy_field == field)
    for field in {entry.policy_field for entry in RETAINED}
}


def cutoff_for(entry: Retained, days: int, *, now: datetime | None = None) -> date | datetime:
    """The boundary below which rows are past this tenant's retention.

    Returned as the same type as the column so the bound parameter does not
    have to be cast on arrival.
    """
    moment = (now or datetime.now(tz=UTC)) - timedelta(days=days)
    return moment.date() if entry.column_type == "Date" else moment


def due(policy) -> list[tuple[Retained, int]]:
    """The tables this tenant's policy retains for less time than the table does.

    A policy equal to the ceiling yields nothing: the table's own TTL already
    does exactly what was promised, and issuing a mutation to delete rows that
    are on their way out anyway is cost with no effect.
    """
    out = []
    for entry in RETAINED:
        days = getattr(policy, entry.policy_field, None)
        if isinstance(days, int) and 0 < days < entry.ceiling_days:
            out.append((entry, days))
    return out


# Bound, never interpolated -- the same rule `analytics.guard` enforces for
# reads, and it matters more here: an unscoped predicate on a DELETE does not
# return the wrong rows, it destroys another tenant's.
DELETE_SQL = (
    "ALTER TABLE {database}.{table} DELETE "
    "WHERE tenant_id = {{tenant_id:String}} AND {column} < {{cutoff:{column_type}}}"
)


def delete_statement(entry: Retained, database: str) -> str:
    return DELETE_SQL.format(
        database=database,
        table=entry.table,
        column=entry.column,
        column_type=entry.column_type,
    )
