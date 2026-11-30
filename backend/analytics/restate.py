"""Fill in a billing mode we learned after the fact.

The mode is stamped at ingestion, which is right for a plan that CHANGES: last
quarter's facts must not be restated by this quarter's plan, or a closed period
silently moves. It is wrong for a plan that is DISCOVERED, and discovery is the
normal case -- telemetry goes on the laptops first and the Admin API connector
is authorised later, so everything before that is stamped unknown and stays that
way forever.

So this fills unknowns only. It never overwrites a known value, which is the
whole distinction: discovery is retroactive, change is not.
"""

from __future__ import annotations

import logging

from django.conf import settings

from analytics.ch import write_client
from tenants.models import Developer

logger = logging.getLogger(__name__)

# Bounded to what the fact table keeps, and applied as a mutation rather than a
# rebuild: only the unknown rows move, so re-deriving the whole window from
# event_raw would be a far larger write for the same result.
LOOKBACK_DAYS = 400


def restate_developer(
    tenant_id: str, developer_id: str, mode: str, *, database: str | None = None
) -> int:
    """Stamp `mode` on this developer's unknown rows. Returns rows matched."""
    # See ingest.tasks._insert's comment: a literal "tokenomics" default here once
    # silently coincided with settings and stops coinciding the moment a
    # deployment configures a different CLICKHOUSE_DATABASE.
    database = database or settings.CLICKHOUSE_DATABASE
    if not mode or mode == "unknown":
        return 0

    ch = write_client(database=database)
    params = {"tenant_id": str(tenant_id), "developer_id": str(developer_id), "mode": mode}

    matched = ch.query(
        f"SELECT count() AS n FROM {database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND developer_id = {developer_id:String} "
        f"AND billing_mode = '' AND ts >= now() - INTERVAL {LOOKBACK_DAYS} DAY",
        parameters=params,
    ).first_row[0]

    if not matched:
        return 0

    # event_raw as well as the fact: it is the reprocessing source, so a later
    # rebuild would otherwise reintroduce the unknowns this just corrected.
    for table in ("event_raw", "fact_api_request"):
        ch.command(
            f"ALTER TABLE {database}.{table} "
            "UPDATE billing_mode = {mode:String} "
            "WHERE tenant_id = {tenant_id:String} AND developer_id = {developer_id:String} "
            f"AND billing_mode = '' AND ts >= now() - INTERVAL {LOOKBACK_DAYS} DAY",
            parameters=params,
            # An ALTER UPDATE is a background mutation: without this the call
            # returns immediately and the rollup rebuild below reads the rows it
            # was supposed to correct, producing a restatement that silently
            # restates nothing.
            settings={"mutations_sync": 1},
        )

    logger.info(
        "Restated billing mode",
        extra={"tenant_id": tenant_id, "developer_id": developer_id, "rows": matched},
    )
    return matched


def rebuild_rollups(tenant_id: str, *, database: str | None = None) -> None:
    """Recompute every rollup for this tenant from the corrected facts.

    Delegates to the scheduled rebuild rather than carrying its own SQL. That
    matters more than the duplication it saves: a restatement that rebuilt the
    rollups differently from the hourly job would leave the two disagreeing
    about the same day, and whichever ran last would win.

    No materialised views to detach any more -- migration 0017 dropped them, so
    the rebuild is the only producer and a delete-then-insert cannot be doubled
    by a view firing for the same rows.
    """
    from analytics.tasks import rebuild

    database = database or settings.CLICKHOUSE_DATABASE
    ch = write_client(database=database)
    # The whole of what we could hold: a restatement corrects history, so a
    # trailing window would leave the corrected part of it unreported.
    start, end = _measured_range(ch, tenant_id, database=database)
    if start is None:
        return
    rebuild(ch, str(tenant_id), start, end, database=database)


def _measured_range(ch, tenant_id: str, *, database: str | None = None):
    """The first and last day this tenant has facts for, or (None, None)."""
    database = database or settings.CLICKHOUSE_DATABASE
    rows = ch.query(
        f"SELECT min(toDate(ts)), max(toDate(ts)) FROM {database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        parameters={"tenant_id": str(tenant_id)},
    ).result_rows
    if not rows or rows[0][0] is None:
        return None, None
    return rows[0][0], rows[0][1]


# The developer/team rebuild SQL that used to live here has moved to
# analytics.tasks alongside every other rollup, and the materialised-view
# definitions are gone with migration 0017. Both are deliberate deletions:
# a second copy of the SQL would drift from the scheduled one, and a spare
# CREATE MATERIALIZED VIEW lying about is how a second producer gets
# reintroduced for a table that must only ever have one.


def restate_metric_origin(*, database: str | None = None) -> int:
    """Stamp `context_source='metric'` on fact rows that predate the stamp.

    Migration 0018 taught `mv_metric_fact` to write `context_source='metric'`,
    which is how the rebuilt rollups (0017, and `analytics.tasks`) tell a
    metric-derived fact row from an event-derived one and count only the
    latter as a request -- the metric path emits four or five points per real
    request, and counting fact rows inflated `requests` by that factor.

    That fix only applies going forward. Every fact row inserted before the
    migration has `context_source=''` regardless of which path produced it, so
    without this the historical rollups stay inflated even after the code is
    fixed -- the classic shape of a bug in this codebase: correct from here on,
    wrong forever in what already happened, and nothing says so.

    The two origins are told apart by an exact join, not a heuristic: the event
    path's `request_uid` is `event_raw.event_uid` verbatim (see `mv_api_request`),
    so a blank-origin fact row is event-derived if and only if its `request_uid`
    is among the api_request events actually recorded, and metric-derived
    otherwise. Verified against this deployment's own history: 1,326 fact rows
    join to a real event, matching event_raw's own count of api_request events
    exactly; the remaining 5,585 do not and are the ones this restates.

    `mutations_sync: 1` for the same reason `restate_developer` uses it: the
    restatement this function exists to run would itself be silently
    incomplete if the caller moved on before the mutation materialised.
    """
    database = database or settings.CLICKHOUSE_DATABASE
    ch = write_client(database=database)
    # Interpolates only the database name, exactly like every other statement
    # in this module; tenant, dates and paging elsewhere in the file are bound
    # parameters, and this statement has none because it is fleet-wide by
    # design (the restatement is a one-off correction for a bug window, not a
    # per-tenant operation any caller needs to scope).
    where = (
        "context_source = '' AND request_uid NOT IN ("  # noqa: S608
        f"SELECT event_uid FROM {database}.event_raw "
        "WHERE event_name = 'claude_code.api_request')"
    )

    # Counted before the mutation, matching restate_developer's pattern: an
    # ALTER TABLE UPDATE's command() response carries no affected-row count in
    # this driver, so the number of rows about to be corrected has to be
    # gathered while they are still identifiable by the WHERE clause.
    matched = ch.query(
        f"SELECT count() AS n FROM {database}.fact_api_request WHERE {where}"  # noqa: S608
    ).first_row[0]
    if not matched:
        return 0

    ch.command(
        f"ALTER TABLE {database}.fact_api_request UPDATE context_source = 'metric' WHERE {where}",
        settings={"mutations_sync": 1},
    )

    logger.info("Restated metric origin", extra={"rows": matched})
    return matched


def restate_tenant(tenant_id: str, *, database: str | None = None) -> int:
    """Apply every known plan to that developer's unknown rows, then rebuild."""
    total = 0
    known = Developer.objects.filter(tenant_id=tenant_id).exclude(billing_mode="unknown")
    for developer in known.only("pk", "billing_mode"):
        total += restate_developer(
            tenant_id, str(developer.pk), developer.billing_mode, database=database
        )

    if total:
        rebuild_rollups(tenant_id, database=database)
    return total
