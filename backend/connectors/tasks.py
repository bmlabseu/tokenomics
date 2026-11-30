"""Scheduled pulls from the Anthropic connectors.

Both sources are re-pulled over a trailing window rather than incrementally:
the Admin API finalises a day some hours after it closes, and Enterprise cost
figures are revised for up to 30 days.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from celery import shared_task
from django.db import transaction

from analytics.restate import restate_tenant
from connectors import anthropic_admin, anthropic_enterprise
from connectors.detect import detect_connector
from connectors.models import ActorType, ConnectorActorDay, Source
from connectors.retry import ConnectorError
from connectors.secrets import SecretUnavailable, decrypt
from identity.plans import record_plan
from pricing.lookup import cost_micros
from pricing.models import TokenType
from tenants.models import AnthropicConnection

logger = logging.getLogger(__name__)

PROVIDER = "anthropic"
Flavor = AnthropicConnection.Flavor


@shared_task(name="connectors.tasks.sync_all_tenants")
def sync_all_tenants() -> int:
    """Fan out one task per connected tenant.

    Fanning out matters: the Enterprise rate limit is per organisation, so one
    slow tenant must not hold the others' windows open behind it.
    """
    tenant_ids = list(AnthropicConnection.objects.values_list("tenant_id", flat=True))
    for tenant_id in tenant_ids:
        sync_tenant.delay(tenant_id)
    return len(tenant_ids)


@shared_task(name="connectors.tasks.sync_tenant")
def sync_tenant(tenant_id: int) -> dict:
    connection = (
        AnthropicConnection.objects.select_related("tenant").filter(tenant_id=tenant_id).first()
    )
    if connection is None:
        return {"tenant_id": tenant_id, "status": "not_connected"}

    if connection.api_flavor in (Flavor.UNKNOWN, Flavor.NO_DATA):
        connection.api_flavor = detect_connector(connection.tenant)

    try:
        if connection.api_flavor == Flavor.ADMIN:
            written = sync_admin(connection)
        elif connection.api_flavor == Flavor.ENTERPRISE:
            written = sync_enterprise(connection)
        else:
            return {"tenant_id": tenant_id, "status": connection.api_flavor}
    except (ConnectorError, SecretUnavailable) as exc:
        # Recorded rather than raised: a beat-driven task that retries on every
        # vendor hiccup turns one outage into a queue full of duplicated work.
        logger.warning("Anthropic sync failed for tenant %s: %s", tenant_id, exc)
        connection.record_error(str(exc))
        return {"tenant_id": tenant_id, "status": "error", "error": str(exc)}

    return {"tenant_id": tenant_id, "status": "ok", "flavor": connection.api_flavor, **written}


def sync_admin(connection: AnthropicConnection) -> dict:
    key = decrypt(connection.admin_key_encrypted)
    end = date.today()
    start = end - timedelta(days=anthropic_admin.RESETTLE_DAYS)

    written = 0
    plans_changed = 0
    for actor_day in anthropic_admin.sync_range(key, start, end, tenant_id=connection.tenant_id):
        written += _write_admin_day(connection.tenant_id, actor_day)

        # The usage report is the only vendor surface that says which plan a
        # person is on, and this was the only caller of it that never asked.
        # Without this, `billing_mode` stays 'unknown' forever: every
        # subscription/metered split in the rollups is then structurally zero
        # and the seat-saving headline reports no seats at all -- a wrong number
        # on the page a CFO reads, from a field that nothing populated.
        #
        # An api_actor is a key rather than a person and holds no seat, so a
        # row with no email is skipped rather than filed against nobody.
        if actor_day.actor_email:
            plans_changed += record_plan(
                connection.tenant_id,
                actor_day.actor_email,
                actor_day.customer_type,
                actor_day.subscription_type or "",
            )

    # A plan is a dated fact about the past, so learning one restates facts we
    # have already priced. Skipped when nothing moved: restatement rewrites
    # rows and rebuilds every rollup for the tenant.
    if plans_changed:
        restate_tenant(str(connection.tenant_id))

    connection.touch()
    return {
        "rows": written,
        "plans": plans_changed,
        "from": start.isoformat(),
        "to": end.isoformat(),
    }


def sync_enterprise(connection: AnthropicConnection) -> dict:
    key = decrypt(connection.analytics_key_encrypted)
    # Today is always incomplete: exports run roughly every four hours.
    end = date.today() - timedelta(days=1)
    start = max(
        end - timedelta(days=anthropic_enterprise.COST_REVISION_DAYS - 1),
        anthropic_enterprise.DATA_FLOOR,
    )
    if start > end:
        return {"rows": 0, "reason": "window is entirely before the data floor"}

    tenant_id = connection.tenant_id
    written = 0

    for row in anthropic_enterprise.user_cost_report(key, tenant_id, start, end):
        written += _upsert(
            tenant_id,
            Source.ENTERPRISE_COST,
            row,
            cost_usd_vendor_micros=row.cost_usd_micros,
        )

    # Usage spans the same window, not a shorter one: without it there is no
    # derived figure to compare the authoritative cost against.
    for row in anthropic_enterprise.user_usage_report(key, tenant_id, start, end):
        tokens = {
            TokenType.INPUT: row.input_tokens,
            TokenType.OUTPUT: row.output_tokens,
            TokenType.CACHE_READ: row.cache_read_tokens,
            TokenType.CACHE_CREATION: row.cache_creation_5m_tokens,
            TokenType.CACHE_CREATION_1H: row.cache_creation_1h_tokens,
        }
        derived, missing = cost_micros(PROVIDER, row.model, tokens, row.day)
        written += _upsert(
            tenant_id,
            Source.ENTERPRISE_USAGE,
            row,
            input_tokens=row.input_tokens,
            output_tokens=row.output_tokens,
            cache_read_tokens=row.cache_read_tokens,
            cache_creation_tokens=row.cache_creation_tokens,
            cost_usd_derived_micros=derived,
            derived_is_partial=bool(missing),
        )

    connection.touch(enterprise=True)
    return {"rows": written, "from": start.isoformat(), "to": end.isoformat()}


def _write_admin_day(tenant_id: int, actor_day) -> int:
    actor_key = actor_day.actor_email or actor_day.actor_api_key_name or ""
    actor_type = ActorType.USER if actor_day.actor_email else ActorType.API_KEY

    # Core metrics are per actor-day, not per model: repeating them on each
    # model row would multiply every session and commit count by the number of
    # models that actor touched.
    written = _upsert_raw(
        tenant_id,
        Source.ADMIN_API,
        actor_day.day,
        actor_key,
        actor_type,
        "",
        sessions=actor_day.sessions,
        lines_added=actor_day.lines_added,
        lines_removed=actor_day.lines_removed,
        commits=actor_day.commits,
        pull_requests=actor_day.pull_requests,
    )

    for usage in actor_day.models:
        tokens = {
            TokenType.INPUT: usage.input_tokens,
            TokenType.OUTPUT: usage.output_tokens,
            TokenType.CACHE_READ: usage.cache_read,
            # The Admin API does not split 5m from 1h cache writes; Claude Code
            # writes 5-minute entries, so that is the rate applied.
            TokenType.CACHE_CREATION: usage.cache_creation,
        }
        derived, missing = cost_micros(PROVIDER, usage.model, tokens, actor_day.day)
        written += _upsert_raw(
            tenant_id,
            Source.ADMIN_API,
            actor_day.day,
            actor_key,
            actor_type,
            usage.model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read,
            cache_creation_tokens=usage.cache_creation,
            cost_usd_vendor_micros=usage.cost_usd_micros,
            cost_usd_derived_micros=derived,
            derived_is_partial=bool(missing),
        )
    return written


def _upsert(tenant_id: int, source: str, row, **fields) -> int:
    return _upsert_raw(
        tenant_id,
        source,
        row.day,
        row.actor_key,
        row.actor_type,
        row.model,
        data_refreshed_at=row.data_refreshed_at,
        **fields,
    )


def _upsert_raw(
    tenant_id: int,
    source: str,
    day: date,
    actor_key: str,
    actor_type: str,
    model: str,
    **fields,
) -> int:
    with transaction.atomic():
        ConnectorActorDay.objects.update_or_create(
            tenant_id=tenant_id,
            source=source,
            day=day,
            actor_key=actor_key,
            model=model,
            defaults={"actor_type": actor_type, **fields},
        )
    return 1
