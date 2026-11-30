"""Mirroring the ruleset version stamp into ClickHouse.

Without it a reported number cannot be traced to the configuration that produced
it, which is the whole point of versioning the rules.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from analytics.ch import write_client
from attribution import close as close_module
from attribution import periods
from attribution.models import AttributionRun

logger = logging.getLogger(__name__)

MIRROR_LOOKBACK = timedelta(hours=1)
BATCH = 5_000

COLUMNS = [
    "tenant_id",
    "repo_key",
    "pr_number",
    "ruleset_version",
    "links_written",
    "ran_at",
    "updated_at",
]


@shared_task(name="attribution.tasks.mirror_attribution_runs")
def mirror_attribution_runs(
    minutes: int | None = None, ch=None, database: str | None = None
) -> int:
    # See ingest.tasks._insert's comment: a literal "tokenomics" default here once
    # silently coincided with settings and stops coinciding the moment a
    # deployment configures a different CLICKHOUSE_DATABASE.
    database = database or settings.CLICKHOUSE_DATABASE
    now = timezone.now()
    since = now - (timedelta(minutes=minutes) if minutes else MIRROR_LOOKBACK)

    runs = (
        AttributionRun.objects.filter(ran_at__gte=since)
        .select_related("pull_request", "pull_request__repository")
        .order_by("pk")
        .iterator(chunk_size=BATCH)
    )
    rows = [
        [
            str(run.tenant_id),
            run.pull_request.repository.repo_key,
            run.pull_request.number,
            run.ruleset_version,
            run.links_written,
            run.ran_at,
            now,
        ]
        for run in runs
    ]
    if not rows:
        return 0

    ch = ch or write_client(database=database)
    for start in range(0, len(rows), BATCH):
        ch.insert(
            "attribution_run",
            rows[start : start + BATCH],
            column_names=COLUMNS,
            database=database,
        )
    return len(rows)


@shared_task(name="attribution.tasks.close_previous_period")
def close_previous_period() -> dict:
    """Close last month for every tenant that is ready.

    Never raises for a single tenant's refusal: a laptop asleep at one
    customer must not stop every other tenant's close from running. A refused
    tenant is simply retried the next day -- the beat schedule runs this daily
    from the 5th through the 12th (`config/celery.py`) for exactly that reason.
    `force` is deliberately never passed here; only a human running the
    management command or the Settings UI can override the guard.
    """
    from tenants.models import Tenant

    period = close_module.previous_period(timezone.now().date())

    closed = 0
    refused = 0
    for tenant in Tenant.objects.all():
        if periods.is_closed(tenant, period):
            continue
        try:
            close_module.close(tenant, period)
            closed += 1
        except close_module.CloseRefused as exc:
            refused += 1
            logger.warning(
                "Monthly close refused",
                extra={
                    "tenant_id": str(tenant.pk),
                    "period": f"{period:%Y-%m}",
                    "open_intervals": exc.check.open_intervals,
                    "late_sessions": exc.check.late_sessions,
                },
            )
    return {"closed": closed, "refused": refused}
