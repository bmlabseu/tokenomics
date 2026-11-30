"""Monthly close, and the append-only corrections that follow it.

A closed period is immutable. A correction is never a mutation: it is an
appended reversal of the old amount plus a re-entry of the new one, which is
FOCUS's Ledger correction style and the only one of Replacement/Delta/Ledger
with inherent auditability. It is also the only one an append-only fact store
can honour.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta
from typing import NamedTuple

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from attribution.buckets import UNALLOCATED
from attribution.models import (
    AttributionRuleSet,
    ClosedPeriod,
    PeriodClosed,
    Restatement,
    period_start,
)
from tenants.models import Tenant


class SnapshotRow(NamedTuple):
    bucket: str
    repo_key: str
    pr_number: int
    developer_id: str
    team_id: str
    requests: int
    cost_usd_derived_micros: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int


SNAPSHOT_COLUMNS = [
    "tenant_id",
    "period",
    "bucket",
    "repo_key",
    "pr_number",
    "developer_id",
    "team_id",
    "requests",
    "cost_usd_derived_micros",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "ruleset_version",
    "snapshot_at",
]

RESTATEMENT_COLUMNS = [
    "tenant_id",
    "period",
    "seq",
    "batch",
    "kind",
    "bucket",
    "repo_key",
    "pr_number",
    "developer_id",
    "team_id",
    "amount_micros",
    "reason",
    "ruleset_version",
    "created_at",
]

# Rows with no PR link are `__unallocated__`, a first-class bucket rather than a
# null repo and a null PR number.
_SNAPSHOT_SQL = """
SELECT
    multiIf(attribution IN ('unattributed', 'repo_only'), '{unallocated}', '') AS bucket,
    repo_key,
    pr_number,
    developer_id,
    team_id,
    count()                          AS requests,
    sum(cost_usd_derived_micros)     AS cost_usd_derived_micros,
    sum(input_tokens)                AS input_tokens,
    sum(output_tokens)               AS output_tokens,
    sum(cache_read_tokens)           AS cache_read_tokens,
    sum(cache_creation_tokens)       AS cache_creation_tokens
FROM {db}.v_request_attributed(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
GROUP BY bucket, repo_key, pr_number, developer_id, team_id
ORDER BY bucket, repo_key, pr_number, developer_id, team_id
"""


def period_bounds(period: date) -> tuple[date, date]:
    first = period.replace(day=1)
    return first, next_period(first) - timedelta(days=1)


def next_period(period: date) -> date:
    return (period.replace(day=28) + timedelta(days=7)).replace(day=1)


def is_closed(tenant: Tenant, moment: datetime | date) -> bool:
    return ClosedPeriod.objects.filter(tenant=tenant, period=period_start(moment)).exists()


def ensure_open(tenant: Tenant, moment: datetime | date) -> None:
    if is_closed(tenant, moment):
        raise PeriodClosed(f"{period_start(moment):%Y-%m} is closed; append a restatement instead")


def read_snapshot(
    ch, tenant_id: str, period: date, database: str | None = None
) -> list[SnapshotRow]:
    # See ingest.tasks._insert's comment: a literal "tokenomics" default here once
    # silently coincided with settings and stops coinciding the moment a
    # deployment configures a different CLICKHOUSE_DATABASE. The SQL formats
    # the database name into the query text itself, so the client's own
    # connected database is irrelevant here -- this is the value that counts.
    resolved = database or settings.CLICKHOUSE_DATABASE
    start, end = period_bounds(period)
    result = ch.query(
        _SNAPSHOT_SQL.format(db=resolved, unallocated=UNALLOCATED),
        parameters={"tenant_id": str(tenant_id), "start": start, "end": end},
    )
    return [SnapshotRow(*row) for row in result.result_rows]


def digest(rows: Sequence[SnapshotRow]) -> str:
    """A stable fingerprint of what was signed off.

    Over the sorted rows, so the same facts always yield the same digest and a
    later drift in the snapshot table is detectable rather than arguable.
    """
    hasher = hashlib.sha256()
    for row in sorted(rows):
        hasher.update("\x1f".join(str(field) for field in row).encode())
        hasher.update(b"\x1e")
    return hasher.hexdigest()


@transaction.atomic
def close_period(
    tenant: Tenant,
    period: date,
    *,
    facts: Iterable[SnapshotRow] | None = None,
    ch=None,
    database: str | None = None,
    ruleset: AttributionRuleSet | None = None,
    closed_by=None,
) -> ClosedPeriod:
    """Snapshot a month's attributed facts and mark it immutable."""
    # Resolved once, unconditionally: needed below even on the `facts is not
    # None` branch, where `_mirror_snapshot` still writes with this name.
    database = database or settings.CLICKHOUSE_DATABASE
    period = period.replace(day=1)
    ensure_open(tenant, period)

    _, last_day = period_bounds(period)
    ruleset = ruleset or AttributionRuleSet.effective(
        tenant, timezone.make_aware(datetime.combine(last_day, time.max))
    )

    if facts is None:
        from analytics.ch import write_client

        ch = ch or write_client(database)
        rows = read_snapshot(ch, str(tenant.pk), period, database)
    else:
        rows = [SnapshotRow(*row) for row in facts]

    closed = ClosedPeriod.objects.create(
        tenant=tenant,
        period=period,
        ruleset=ruleset,
        ruleset_version=ruleset.version,
        fact_digest=digest(rows),
        row_count=len(rows),
        cost_usd_derived_micros=sum(row.cost_usd_derived_micros for row in rows),
        closed_by=closed_by,
    )

    if ch is not None:
        _mirror_snapshot(ch, closed, rows, database)
    return closed


def _mirror_snapshot(ch, closed: ClosedPeriod, rows: Sequence[SnapshotRow], database: str) -> None:
    if rows:
        ch.insert(
            "closed_period_fact",
            [
                [
                    str(closed.tenant_id),
                    closed.period,
                    *row,
                    closed.ruleset_version,
                    closed.closed_at,
                ]
                for row in rows
            ],
            column_names=SNAPSHOT_COLUMNS,
            database=database,
        )
    ch.insert(
        "closed_period",
        [
            [
                str(closed.tenant_id),
                closed.period,
                closed.ruleset_version,
                closed.fact_digest,
                closed.row_count,
                closed.cost_usd_derived_micros,
                closed.closed_at,
            ]
        ],
        column_names=[
            "tenant_id",
            "period",
            "ruleset_version",
            "fact_digest",
            "row_count",
            "cost_usd_derived_micros",
            "closed_at",
        ],
        database=database,
    )


class Correction(NamedTuple):
    """One line to restate: what was reported, and what it should have been."""

    from_micros: int
    to_micros: int
    bucket: str = ""
    repo_key: str = ""
    pr_number: int = 0
    developer_id: str = ""
    team_id: str = ""


@transaction.atomic
def restate(
    tenant: Tenant,
    period: date,
    corrections: Iterable[Correction],
    reason: str,
    *,
    ch=None,
    database: str | None = None,
    created_by=None,
    ruleset_version: int | None = None,
) -> list[Restatement]:
    """Append a reversal and a re-entry per correction. Nothing is updated."""
    database = database or settings.CLICKHOUSE_DATABASE
    period = period.replace(day=1)
    closed = ClosedPeriod.objects.select_for_update().filter(tenant=tenant, period=period).first()
    if closed is None:
        raise ValueError(f"{period:%Y-%m} is not closed; correct it by re-attributing")

    batch = uuid.uuid4()
    seq = (
        Restatement.objects.filter(closed_period=closed)
        .order_by("-seq")
        .values_list("seq", flat=True)
        .first()
        or 0
    )
    version = closed.ruleset_version if ruleset_version is None else ruleset_version

    legs = []
    for correction in corrections:
        for kind, amount in (
            (Restatement.Kind.REVERSAL, -correction.from_micros),
            (Restatement.Kind.REENTRY, correction.to_micros),
        ):
            seq += 1
            legs.append(
                Restatement(
                    tenant=tenant,
                    closed_period=closed,
                    seq=seq,
                    batch=batch,
                    kind=kind,
                    bucket=correction.bucket,
                    repo_key=correction.repo_key,
                    pr_number=correction.pr_number,
                    developer_id=correction.developer_id,
                    team_id=correction.team_id,
                    amount_micros=amount,
                    reason=reason,
                    ruleset_version=version,
                    created_by=created_by,
                )
            )
    Restatement.objects.bulk_create(legs)

    if ch is not None:
        ch.insert(
            "restatement",
            [
                [
                    str(leg.tenant_id),
                    period,
                    leg.seq,
                    str(leg.batch),
                    leg.kind,
                    leg.bucket,
                    leg.repo_key,
                    leg.pr_number,
                    leg.developer_id,
                    leg.team_id,
                    leg.amount_micros,
                    leg.reason,
                    leg.ruleset_version,
                    leg.created_at,
                ]
                for leg in legs
            ],
            column_names=RESTATEMENT_COLUMNS,
            database=database,
        )
    return legs


def ledger_total_micros(closed: ClosedPeriod) -> int:
    """The period as it stands now: what was closed, plus every restatement."""
    adjustments = sum(
        Restatement.objects.filter(closed_period=closed).values_list("amount_micros", flat=True)
    )
    return closed.cost_usd_derived_micros + adjustments
