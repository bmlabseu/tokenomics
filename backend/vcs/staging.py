"""Raw API payloads, stored before anything interprets them.

DevLake's collect -> extract -> convert, and the consequence is the point:
backfill and restatement replay from these rows and never re-hit the provider.
That is a better answer to a rate limit than any limiter.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db import IntegrityError, models, transaction
from django.utils import timezone

from tenants.models import Tenant


class RawPayload(models.Model):
    """One response body, exactly as the provider sent it."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="raw_payloads")
    provider = models.CharField(max_length=20)
    connection_id = models.PositiveIntegerField(default=0)
    endpoint = models.CharField(max_length=64)

    # The entity's deterministic domain id. The same PR from a webhook and from
    # a backfill lands on one row instead of two.
    external_id = models.CharField(max_length=400)

    # The entity's own timestamp where the payload carries one, so a replay
    # window means "PRs updated in March", not "rows we happened to fetch then".
    occurred_at = models.DateTimeField(db_index=True)
    fetched_at = models.DateTimeField()

    body = models.JSONField()

    class Meta:
        # Declared explicitly: this module is imported from vcs.apps.ready(),
        # not from vcs.models.
        app_label = "vcs"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "provider", "connection_id", "endpoint", "external_id"],
                name="vcs_rawpayload_unique",
            )
        ]
        indexes = [
            models.Index(fields=["tenant", "provider", "endpoint", "occurred_at"]),
            models.Index(fields=["tenant", "fetched_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.provider}/{self.endpoint}/{self.external_id}"


class WebhookDelivery(models.Model):
    """One provider delivery id we have already accepted.

    A signature proves who sent a body, not that we have not seen it before.
    Every provider stamps a per-delivery id; remembering it turns a replayed or
    redelivered request into an acknowledgement instead of a second pass
    through the convert stage.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="webhook_deliveries")
    provider = models.CharField(max_length=20)
    delivery_id = models.CharField(max_length=128)
    raw_payload = models.ForeignKey(
        RawPayload, null=True, blank=True, on_delete=models.SET_NULL, related_name="deliveries"
    )
    received_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = "vcs"
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "delivery_id"], name="vcs_webhookdelivery_unique"
            )
        ]
        indexes = [models.Index(fields=["tenant", "received_at"])]


@dataclass(frozen=True)
class RawRecord:
    """What a collector yields. Carries no interpretation of the body."""

    endpoint: str
    external_id: str
    body: Any
    occurred_at: datetime | None = None


def store(
    tenant: Tenant,
    record: RawRecord,
    *,
    provider: str,
    connection_id: int = 0,
    fetched_at: datetime | None = None,
) -> RawPayload:
    """Persist one raw record. Re-fetching the same entity updates it in place,
    unless the re-fetch describes an older state."""
    now = fetched_at or timezone.now()
    occurred_at = record.occurred_at or now

    with transaction.atomic():
        existing = (
            RawPayload.objects.select_for_update()
            .filter(
                tenant=tenant,
                provider=provider,
                connection_id=connection_id,
                endpoint=record.endpoint,
                external_id=record.external_id,
            )
            .first()
        )
        if existing is None:
            return RawPayload.objects.create(
                tenant=tenant,
                provider=provider,
                connection_id=connection_id,
                endpoint=record.endpoint,
                external_id=record.external_id,
                occurred_at=occurred_at,
                fetched_at=now,
                body=record.body,
            )
        # Providers do not guarantee delivery order and GitHub redelivers on
        # purpose. The stored body is the entity as of `occurred_at`; a payload
        # describing an earlier state must not replace a later one, or a
        # merged PR reopens and its attribution window runs to now(). Equal
        # timestamps still update: the same instant is a refetch, not a
        # regression. A payload with no timestamp of its own (`occurred_at`
        # falls back to now) is treated as current -- every provider module
        # sets it from the entity's updated_at, so that path is the exception.
        if occurred_at < existing.occurred_at:
            existing.fetched_at = now
            existing.save(update_fields=["fetched_at"])
            return existing
        existing.occurred_at = occurred_at
        existing.fetched_at = now
        existing.body = record.body
        existing.save(update_fields=["occurred_at", "fetched_at", "body"])
        return existing


def remember_delivery(tenant: Tenant, *, provider: str, delivery_id: str, raw_payload=None) -> bool:
    """Record a delivery id. False means we had already seen it."""
    if not delivery_id:
        # No id to remember: the provider (or a proxy) stripped it. Process the
        # body -- the occurred_at guard in store() still refuses a regression.
        return True
    try:
        with transaction.atomic():
            WebhookDelivery.objects.create(
                tenant=tenant,
                provider=provider,
                delivery_id=delivery_id[:128],
                raw_payload=raw_payload,
            )
    except IntegrityError:
        return False
    return True


def store_all(
    tenant: Tenant, records, *, provider: str, connection_id: int = 0
) -> list[RawPayload]:
    return [
        store(tenant, record, provider=provider, connection_id=connection_id) for record in records
    ]


def replay(
    tenant: Tenant,
    *,
    provider: str | None = None,
    endpoint: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    connection_id: int | None = None,
) -> Iterator[RawPayload]:
    """Stored raw for a window, oldest first. Makes no network call, ever."""
    query = RawPayload.objects.filter(tenant=tenant)
    if provider:
        query = query.filter(provider=provider)
    if endpoint:
        query = query.filter(endpoint=endpoint)
    if connection_id is not None:
        query = query.filter(connection_id=connection_id)
    if start:
        query = query.filter(occurred_at__gte=start)
    if end:
        query = query.filter(occurred_at__lt=end)
    return query.order_by("occurred_at", "pk").iterator(chunk_size=500)
