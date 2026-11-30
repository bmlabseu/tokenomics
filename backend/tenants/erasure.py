"""GDPR erasure: anonymise a developer, and remove their rows from ClickHouse.

Unlike `retention.due()` -- which only ever narrows a time window on a
hand-maintained table list, cross-checked against the migrations by
`test_retention.py` -- this discovers, at the moment it runs, every
ClickHouse table that actually has a `developer_id` column
(`system.columns`), rather than hard-coding one. Erasure is triggered once,
by a person exercising a legal right, and a table shipped after this code
was written must still be swept without anyone remembering to add it to a
list here.

Two different things happen to a swept table, decided by whether it carries
a cost column:

- **Cost-bearing** (`fact_api_request` and anything like it): the row
  survives with `developer_id` reassigned to `attribution.buckets.UNALLOCATED`
  and `user_email` blanked. Deleting the row outright would quietly shrink
  every total derived from it -- CLAUDE.md invariant 11 says shared and
  unattributed cost are rows, not nulls, and erasure is not an exception to
  that: the money the organisation was actually charged must not vanish
  because the person who spent it exercised a privacy right.
- **Everything else** (`fact_tool_decision`, and any other table with no
  cost column): the row is deleted outright. There is no total to protect.

Rollup tables (`agg_developer_daily` and friends) are never mutated
directly -- `analytics.tasks.rebuild` already does a full DELETE-then-INSERT
per tenant per day range from the now-reassigned fact tables, which is
exactly "the rollups get rebuilt for the affected days" and leaves no
separate table list to keep in sync with `rebuild`'s own.

`closed_period_fact` and `restatement` are deliberately excluded: they are
the signed-off financial ledger `attribution.periods.close_period` produces,
immutable everywhere else in this codebase. Scrubbing a name out of a closed
month's ledger is a legal question (data protection vs. financial
record-keeping obligations) this code does not resolve on its own --
documented in docs/operations.md's "Data subject requests" section as a
known, deliberate limitation rather than silently mutating an audited
financial record.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date

from django.db import transaction

from attribution.buckets import UNALLOCATED
from ingest.models import Session as IngestSession
from tenants.models import Developer, DeveloperIdentity, Tenant

# Immutable financial records -- see the module docstring.
EXCLUDED_TABLES = frozenset({"closed_period_fact", "restatement"})

# Restricted to physical tables with a `ts` column -- this codebase's
# convention for a row-level fact table, as opposed to a `day`-keyed rollup
# like `agg_developer_daily`. A rollup's own `developer_id` and `cost_*`
# columns are `AggregateFunction` states: they cannot be scanned with a plain
# aggregate or written with a plain scalar the way this module's UPDATE/DELETE
# statements do, and they do not need to be -- `rebuild()` already replaces
# them wholesale from the (now-reassigned) fact tables for the affected days.
#
# `engine NOT LIKE '%View%'` excludes both plain views and, critically, the
# materialized views themselves (`mv_api_request`, `mv_metric_fact`): a
# MATERIALIZED VIEW declares an explicit output column list matching its
# target table, so it shows up in `system.columns` with `ts`/`developer_id`
# too even though it stores no rows of its own -- `ALTER TABLE` on the view
# object fails outright ("execute the statement directly on it").
_TABLES_WITH_DEVELOPER_ID_SQL = """
SELECT DISTINCT c.table
FROM system.columns AS c
INNER JOIN system.tables AS t ON t.database = c.database AND t.name = c.table
WHERE c.database = {database:String}
  AND c.name = 'developer_id'
  AND t.engine NOT LIKE '%View%'
  AND c.table IN (
      SELECT table FROM system.columns
      WHERE database = {database:String} AND name = 'ts'
  )
"""

_COST_COLUMN_SQL = """
SELECT count() > 0
FROM system.columns
WHERE database = {database:String}
  AND table = {table:String}
  AND name LIKE 'cost_%'
"""

_HAS_USER_EMAIL_SQL = """
SELECT count() > 0
FROM system.columns
WHERE database = {database:String}
  AND table = {table:String}
  AND name = 'user_email'
"""

_DATE_RANGE_SQL = """
SELECT min(toDate(ts)), max(toDate(ts))
FROM {database}.{table}
WHERE tenant_id = {{tenant_id:String}} AND developer_id = {{developer_id:String}}
"""

_REASSIGN_SQL = (
    "ALTER TABLE {database}.{table} UPDATE developer_id = {{unallocated:String}}{email_clause} "
    "WHERE tenant_id = {{tenant_id:String}} AND developer_id = {{developer_id:String}}"
)

_DELETE_SQL = (
    "ALTER TABLE {database}.{table} DELETE "
    "WHERE tenant_id = {{tenant_id:String}} AND developer_id = {{developer_id:String}}"
)


@dataclass(frozen=True)
class ErasureResult:
    tombstone: str
    clickhouse_tables_reassigned: list[str]
    clickhouse_tables_deleted: list[str]
    postgres_sessions_deleted: int
    affected_days: tuple[date, date] | None


def _tables_with_developer_id(ch, database: str) -> list[str]:
    rows = ch.query(_TABLES_WITH_DEVELOPER_ID_SQL, parameters={"database": database}).result_rows
    return [row[0] for row in rows if row[0] not in EXCLUDED_TABLES]


def _has_cost_column(ch, database: str, table: str) -> bool:
    rows = ch.query(_COST_COLUMN_SQL, parameters={"database": database, "table": table}).result_rows
    return bool(rows and rows[0][0])


def _has_user_email(ch, database: str, table: str) -> bool:
    rows = ch.query(
        _HAS_USER_EMAIL_SQL, parameters={"database": database, "table": table}
    ).result_rows
    return bool(rows and rows[0][0])


def erase_from_clickhouse(
    ch, tenant_id: str, developer_id: str, database: str
) -> tuple[list[str], list[str], tuple[date, date] | None]:
    """Sweep every table carrying this developer's id.

    Returns (reassigned tables, deleted tables, affected day range). The day
    range is read from `fact_api_request` (or whichever cost-bearing table
    reports one first) before it is mutated, so the caller can hand it
    straight to `analytics.tasks.rebuild`.
    """
    reassigned: list[str] = []
    deleted: list[str] = []
    affected: tuple[date, date] | None = None

    for table in _tables_with_developer_id(ch, database):
        has_cost = _has_cost_column(ch, database, table)

        if has_cost and affected is None:
            range_rows = ch.query(
                _DATE_RANGE_SQL.format(database=database, table=table),
                parameters={"tenant_id": tenant_id, "developer_id": developer_id},
            ).result_rows
            if range_rows and range_rows[0][0] is not None:
                affected = (range_rows[0][0], range_rows[0][1])

        if has_cost:
            email_clause = ", user_email = ''" if _has_user_email(ch, database, table) else ""
            ch.command(
                _REASSIGN_SQL.format(database=database, table=table, email_clause=email_clause),
                parameters={
                    "tenant_id": tenant_id,
                    "developer_id": developer_id,
                    "unallocated": UNALLOCATED,
                },
            )
            reassigned.append(table)
        else:
            ch.command(
                _DELETE_SQL.format(database=database, table=table),
                parameters={"tenant_id": tenant_id, "developer_id": developer_id},
            )
            deleted.append(table)

    return reassigned, deleted, affected


@transaction.atomic
def _anonymise_postgres(tenant: Tenant, developer: Developer) -> tuple[str, int]:
    tombstone = f"erased-{uuid.uuid4().hex[:12]}"

    # The raw (kind, value) pairs -- git email, VCS login, Anthropic account
    # UUID -- are the PII itself, not metadata about it. Nothing recoverable
    # is served by anonymising them in place rather than deleting them.
    DeveloperIdentity.objects.filter(tenant=tenant, developer=developer).delete()

    # Session-level git context: which repos and branches this person worked
    # in. `SessionInterval` cascades from `Session`'s own on_delete=CASCADE.
    sessions_deleted, _ = IngestSession.objects.filter(tenant=tenant, developer=developer).delete()

    from identity.models import Account
    from identity.models import User as IdentityUser

    try:
        identity_user = developer.identity_user
    except IdentityUser.DoesNotExist:
        identity_user = None
    if identity_user is not None:
        # Deleting the User cascades to UserAccount (on_delete=CASCADE from
        # the account side), but Account rows are independent of User and
        # would otherwise survive, orphaned, still carrying a raw email or
        # VCS login.
        Account.objects.filter(tenant=tenant, link__user=identity_user).delete()
        identity_user.delete()

    developer.display_name = tombstone
    developer.avatar_url = ""
    # Erasure implies the reporting objection too -- a tombstoned developer
    # must never resurface under DEVELOPER_SUMMARY_SELF or any individual
    # view even if a future policy change widened who may see individuals.
    developer.excluded_from_reporting = True
    developer.save(update_fields=["display_name", "avatar_url", "excluded_from_reporting"])

    return tombstone, sessions_deleted


def erase_developer(
    tenant: Tenant, developer: Developer, *, ch=None, database: str | None = None
) -> ErasureResult:
    """Anonymise `developer` in Postgres and sweep them out of ClickHouse.

    Irreversible: there is no undo, by design -- the raw identifiers this
    deletes are exactly what a restore would need to bring the person back,
    and a restorable erasure is not an erasure.
    """
    from django.conf import settings

    from analytics.ch import write_client
    from analytics.tasks import rebuild

    database = database or settings.CLICKHOUSE_DATABASE
    developer_id = str(developer.pk)

    tombstone, sessions_deleted = _anonymise_postgres(tenant, developer)

    client = ch or write_client(database)
    reassigned, deleted, affected = erase_from_clickhouse(
        client, str(tenant.pk), developer_id, database
    )

    if affected is not None:
        rebuild(client, str(tenant.pk), affected[0], affected[1], database=database)

    return ErasureResult(
        tombstone=tombstone,
        clickhouse_tables_reassigned=reassigned,
        clickhouse_tables_deleted=deleted,
        postgres_sessions_deleted=sessions_deleted,
        affected_days=affected,
    )
