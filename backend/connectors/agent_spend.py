"""Mirror `connectors.litellm.AgentSpendRow` into the ClickHouse fact store.

`AgentSpendRow` has existed since the LiteLLM connector landed, and nothing
ever read it: the README called this "built, not yet reachable" and
`docs/subject-model.md` tracked the gap as DIR-04. This module is what closes
it, following the shape `ingest.tasks.mirror_session_intervals` already
established for a Postgres -> ClickHouse mirror, with one deliberate
difference explained below.

Rows land as agent-subject facts on `fact_api_request`
(`subject_type='agent'`) rather than on a parallel table -- see
`clickhouse/migrations/0024_agent_subjects.sql` for why. They carry no
session or developer: a production agent has no laptop and no working
directory (docs/subject-model.md). `repo_key`/`pr_number`
(`clickhouse/migrations/0027_agent_repo_linkage.sql`) are the one exception,
and only when `AgentSpendRow` carries a declared one -- there is no git
context to ASOF-join against on this side, so an agent row's repo is always
asserted by whoever ran it, never inferred.

Landing in `fact_api_request` makes the rows visible to `agg_agent_daily` and
`agg_agent_repo_daily` the same way person facts reach their own rollups:
through `analytics.tasks.rebuild`'s next scheduled pass, not through a
materialised view. Migration 0017 killed the fact-table-triggered MVs for
exactly this kind of table, so neither rollup was ever given one -- see that
migration and 0024's header for the "one producer per rollup" reasoning.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from analytics.ch import write_client
from connectors.litellm import AgentSpendRow

# `mirror_session_intervals` gets its idempotency from ClickHouse's own
# ReplacingMergeTree dedup on the interval table. `fact_api_request` is a
# plain MergeTree until migration 0025 makes it a ReplacingMergeTree keyed on
# request_uid, so relying on the same trick here would double-count an agent
# request every time an overlapping LiteLLM poll window re-touches its row.
# A per-row watermark (`AgentSpendRow.mirrored_at`) is exactly-once regardless
# of the fact table's engine, and keeps working unchanged once 0025 lands.
BATCH = 5_000

# Deterministic per tenant+request, so re-deriving it (a re-mirror after a
# manual repair, a future backfill) never produces a second identity for the
# same LiteLLM request. Namespaced by tenant because LiteLLM's request_id is
# only unique within one proxy, and two tenants could in principle run the
# same proxy version with colliding ids.
_UID_NAMESPACE = uuid.UUID("6f1f9b2a-3f0a-4e2b-9b7b-9a6e6b6f9c11")

COLUMNS = [
    "tenant_id",
    "ts",
    "session_id",
    "request_uid",
    "user_email",
    "user_account_uuid",
    "organization_id",
    "model",
    "input_tokens",
    "output_tokens",
    "cost_usd_vendor_micros",
    "cost_usd_derived_micros",
    "duration_ms",
    "request_id",
    "team_id",
    "developer_id",
    "tool",
    "context_source",
    "billing_mode",
    "subject_type",
    "agent_service",
    "agent_environment",
    "owning_team",
    "customer",
    "repo_key",
    "pr_number",
]


def _request_uid(tenant_id: int, request_id: str) -> str:
    return str(uuid.uuid5(_UID_NAMESPACE, f"{tenant_id}:{request_id}"))


def _duration_ms(row: AgentSpendRow) -> int:
    if row.ended_at is None:
        return 0
    return max(0, int((row.ended_at - row.started_at).total_seconds() * 1000))


def _row(row: AgentSpendRow) -> list:
    return [
        str(row.tenant_id),
        row.started_at,
        "",  # session_id -- an agent request has no session timeline to join.
        _request_uid(row.tenant_id, row.request_id),
        "",  # user_email -- no person; identity resolution is a person-side
        "",  # user_account_uuid   problem only (docs/subject-model.md).
        row.organization_external_id,
        row.model,
        row.prompt_tokens,
        row.completion_tokens,
        row.cost_usd_vendor_micros or 0,
        row.cost_usd_derived_micros,
        _duration_ms(row),
        row.request_id,
        row.team_external_id,
        "",  # developer_id
        "litellm",
        "agent",
        "",  # billing_mode -- no seat concept on the agent side yet.
        AgentSpendRow.SUBJECT_TYPE,
        row.service or row.subject_id,
        row.environment,
        row.team_external_id,
        row.customer,
        # Declared linkage only (clickhouse/migrations/0027) -- '' / 0 when
        # nobody tagged the request, which is the `__unallocated__` state
        # `analytics.queries.spend_flow` renders for the agent-side repo axis.
        row.repo_key,
        row.pr_number,
    ]


def mirror_agent_spend(ch=None, database: str | None = None) -> int:
    """Copy every not-yet-mirrored agent spend row into ClickHouse.

    Runs in bounded batches and marks each batch mirrored before moving on, so
    a crash mid-run leaves the un-mirrored tail for the next invocation
    instead of re-inserting what already landed.
    """
    resolved = database or settings.CLICKHOUSE_DATABASE
    ch = ch or write_client(database=resolved)

    total = 0
    while True:
        chunk = list(AgentSpendRow.objects.filter(mirrored_at__isnull=True).order_by("pk")[:BATCH])
        if not chunk:
            break

        ch.insert(
            "fact_api_request",
            [_row(row) for row in chunk],
            column_names=COLUMNS,
            database=resolved,
        )
        now: datetime = timezone.now()
        AgentSpendRow.objects.filter(pk__in=[row.pk for row in chunk]).update(mirrored_at=now)
        total += len(chunk)

        if len(chunk) < BATCH:
            break

    return total


@shared_task(name="connectors.agent_spend.mirror_agent_spend")
def mirror_agent_spend_task() -> int:
    return mirror_agent_spend()
