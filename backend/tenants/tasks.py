"""Scheduled work that belongs to the tenant rather than to its data.

Today that is one job: enforcing a retention policy the table TTLs cannot
express. See `tenants.retention` for why it exists and what it refuses to do.
"""

from __future__ import annotations

import logging
from datetime import datetime

from celery import shared_task
from django.conf import settings

from analytics.ch import write_client
from analytics.guard import TenantQuery
from tenants import retention

logger = logging.getLogger(__name__)

# ALTER ... DELETE is a mutation: ClickHouse rewrites the affected parts in the
# background and the statement returns as soon as the mutation is accepted.
#
# Waiting is the wrong default here. A tenant shortening retention on a year of
# data can take minutes to rewrite, and a beat task holding a worker for that
# starves the queue for everyone else. So we fire and check: the mutation is
# issued asynchronously, and the same task reads `system.mutations` for
# failures left behind by previous runs. A mutation that cannot apply otherwise
# fails silently forever, which for a deletion job means telling a customer
# their data is gone while it is not.
MUTATIONS_SYNC = 0


@shared_task(name="tenants.tasks.enforce_retention")
def enforce_retention(
    *,
    database: str | None = None,
    now: datetime | None = None,
    mutations_sync: int = MUTATIONS_SYNC,
    client=None,
) -> dict:
    """Delete rows older than each tenant's policy, where the TTL cannot.

    Returns a summary rather than nothing, so the beat log carries evidence the
    job did something. A destructive job whose only output is "succeeded" is
    indistinguishable from one that silently matched no tenants.
    """
    from tenants.models import DataPolicy

    database = database or settings.CLICKHOUSE_DATABASE
    # Injected by the ClickHouse tests, which run against a throwaway database
    # on whichever server they found -- the same shape analytics.tasks.rebuild
    # uses, and the reason is the same: `write_client` reads Django settings,
    # and a test that found its server another way would silently point this at
    # a different one.
    client = client or write_client(database)

    issued, failed_tenants = 0, 0
    for policy in DataPolicy.objects.select_related("tenant").iterator():
        pending = retention.due(policy)
        if not pending:
            continue
        try:
            issued += _apply(client, database, policy.tenant_id, pending, now, mutations_sync)
        except Exception:
            # One tenant's mutation failing must not stop the rest: the others
            # are each under their own retention promise, and skipping them
            # because of an unrelated tenant breaks a commitment for a reason
            # that has nothing to do with them.
            failed_tenants += 1
            logger.exception("Retention failed", extra={"tenant_id": policy.tenant_id})

    stuck = failed_mutations(client, database)
    if stuck:
        logger.error(
            "Retention mutations are failing and rows are not being deleted",
            extra={"mutations": stuck[:10], "count": len(stuck)},
        )

    summary = {
        "statements": issued,
        "tenants_failed": failed_tenants,
        "mutations_stuck": len(stuck),
    }
    logger.info("Retention pass complete", extra=summary)
    return summary


def _apply(client, database: str, tenant_id, pending, now, mutations_sync: int) -> int:
    issued = 0
    for entry, days in pending:
        sql = retention.delete_statement(entry, database)
        # The same check the read path applies, for a stronger reason: an
        # unscoped predicate on a SELECT returns the wrong rows, an unscoped
        # predicate here destroys another tenant's.
        TenantQuery._assert_scoped(sql)
        client.command(
            sql,
            parameters={
                "tenant_id": str(tenant_id),
                "cutoff": retention.cutoff_for(entry, days, now=now),
            },
            settings={"mutations_sync": mutations_sync},
        )
        issued += 1
    return issued


def failed_mutations(client, database: str) -> list[str]:
    """Mutations that ClickHouse has given up on, newest first.

    Read from `system.mutations` rather than tracked ourselves: a mutation can
    fail long after the statement that created it returned, and this is the
    only place that fact is recorded.
    """
    rows = client.query(
        "SELECT table, mutation_id, latest_fail_reason "
        "FROM system.mutations "
        "WHERE database = {database:String} AND is_done = 0 AND latest_fail_reason != '' "
        "ORDER BY create_time DESC LIMIT 100",
        parameters={"database": database},
    )
    return [f"{table}/{mutation}: {reason}" for table, mutation, reason in rows.result_rows]
