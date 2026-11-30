"""Generic, credential-driven sync for the non-Anthropic providers.

Anthropic has its own bespoke connector (`connectors.tasks`) because its two
credential flavours gate two different reports and its rows carry email, session
and commit attribution nothing else reports. Every other provider -- Mistral,
DeepSeek, AWS Bedrock, Google Vertex Agent Engine, and the ones after them --
shares one shape instead: a credential, a capability set, and a stream of
`UsageRecord`s that all want the same treatment.

This module is that shared treatment. One stored credential per (tenant,
provider), one writer that turns a `UsageRecord` into a derived-cost fact, and
one sync that fans out over every enabled connection. Providers register facing
`base.py`; nothing here knows a vendor's wire format.

Choosing a new fact model rather than extending `ConnectorActorDay` is
deliberate. That model's `Source` choices are Anthropic's three reports and its
`ActorType` is user-vs-api-key; a provider key like `google_vertex_agent_engine`
does not fit its `source` column (24 chars) and a managed agent is neither a
user nor an API key. Forcing those into the Anthropic shape would store a
dimension we did not have, which is the exact failure this package exists to
avoid.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import date, timedelta

from celery import shared_task
from django.db import models, transaction
from django.utils import timezone

from connectors import base
from connectors.base import (
    BillingMode,
    ManagedAgentProvider,
    ProviderError,
    SubjectKind,
    UsageRecord,
    Window,
)
from connectors.models import FINALITY_DAYS
from connectors.secrets import SecretUnavailable, decrypt, encrypt
from pricing.lookup import cost_micros
from pricing.models import TokenType
from tenants.models import Tenant

logger = logging.getLogger(__name__)

# Same trailing re-pull the Anthropic connectors use: a vendor finalises a day
# some hours after it closes, and managed platforms (Bedrock, Vertex) keep
# filling in a period for up to an hour after the fact. Re-reading three days is
# cheap and is the only way a same-day read is not quietly undercounted.
RESETTLE_DAYS = 3


# ---------------------------------------------------------------------------
# Stored state
# ---------------------------------------------------------------------------


class ProviderBillingMode(models.TextChoices):
    """`base.BillingMode`, as the value the fact row stores.

    A separate TextChoices rather than reusing the StrEnum: a CharField needs
    the `choices` pair shape, and keeping them adjacent makes the mapping in
    `build_usage_row` auditable in one place.
    """

    METERED = "metered", "Metered"
    SUBSCRIPTION = "subscription", "Subscription"
    COMMITTED = "committed", "Committed"
    UNKNOWN = "unknown", "Unknown"


class ConnectorConnection(models.Model):
    """One tenant's credential for one provider, encrypted at rest.

    The credential is the raw material a provider's constructor wants -- an API
    key, a trio of AWS access keys, a service-account JSON -- so it is stored as
    a single encrypted JSON blob rather than a typed field per vendor. Non-secret
    configuration (region, project, workspace, location) lives in `config`, out
    of the encryption envelope so an operator can read it without the key.
    """

    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="connector_connections"
    )
    # The `base` registry key: "mistral", "aws_bedrock", "google_vertex_agent_engine".
    provider = models.CharField(max_length=64)

    # Non-secret constructor input the provider still needs: region, project id,
    # workspace id, location.
    config = models.JSONField(default=dict, blank=True)

    # Encrypted JSON of the credential dict the provider's constructor consumes.
    creds_encrypted = models.BinaryField(null=True, blank=True)

    enabled = models.BooleanField(default=True)

    last_error = models.TextField(blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "connectors"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "provider"], name="connectors_connection_unique"
            )
        ]

    def __str__(self) -> str:
        return f"{self.provider}@{self.tenant_id}"

    def set_creds(self, creds: dict) -> None:
        self.creds_encrypted = encrypt(json.dumps(creds))

    @property
    def creds(self) -> dict:
        try:
            return json.loads(decrypt(self.creds_encrypted))
        except (ValueError, SecretUnavailable) as exc:
            # A malformed blob is a configuration error, not a transient one.
            raise ProviderError(f"Could not read credentials for {self.provider}: {exc}") from exc

    def touch(self) -> None:
        self.synced_at = timezone.now()
        self.last_error = ""
        self.last_error_at = None
        self.save(update_fields=["synced_at", "last_error", "last_error_at"])

    def record_error(self, message: str) -> None:
        self.last_error = message[:2000]
        self.last_error_at = timezone.now()
        self.save(update_fields=["last_error", "last_error_at"])


class ProviderDay(models.Model):
    """One (provider, day, subject, model) fact, derived and priced from our table.

    Mirrors `UsageRecord`, not `ConnectorActorDay`: a subject here is any of the
    four `SubjectKind`s (a managed agent is not a user and not an API key), and
    the billing-mode column is the `base.BillingMode` rung, not an Anthropic
    report name.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="provider_days")
    # `SubjectRef.namespace`, so two vendors' ids never collide and pricing can
    # resolve against the same name the price table uses.
    provider = models.CharField(max_length=64)

    day = models.DateField()

    # The subject `external_id`, namespaced by `provider`. Blank for the rare
    # record that never names a subject; the unique constraint forces it to "".
    subject_kind = models.CharField(
        max_length=16,
        choices=[(k.value, k.value) for k in SubjectKind],
        default=SubjectKind.AGGREGATE.value,
    )
    subject_id = models.CharField(max_length=320, blank=True)

    model = models.CharField(max_length=200, blank=True)

    input_tokens = models.BigIntegerField(default=0)
    output_tokens = models.BigIntegerField(default=0)
    cache_read_tokens = models.BigIntegerField(default=0)
    cache_creation_tokens = models.BigIntegerField(default=0)
    reasoning_tokens = models.BigIntegerField(default=0)

    billing_mode = models.CharField(
        max_length=16, choices=ProviderBillingMode.choices, default=ProviderBillingMode.UNKNOWN
    )

    cost_usd_vendor_micros = models.BigIntegerField(null=True, blank=True)
    cost_usd_derived_micros = models.BigIntegerField(null=True, blank=True)
    # True when at least one token type had no price row: the derived figure is
    # a floor, never a total.
    derived_is_partial = models.BooleanField(default=False)

    # Billed quantities that are not tokens (vCPU-seconds, GiB-seconds), in
    # micro-units, and free-form dimensions. Both are kept so the fact row stays
    # lossless rather than silently dropping what the publisher reported.
    quantities = models.JSONField(default=dict, blank=True)
    dimensions = models.JSONField(default=dict, blank=True)

    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "connectors"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "provider", "day", "subject_id", "model"],
                name="connectors_providerday_unique",
            )
        ]
        indexes = [
            models.Index(fields=["tenant", "provider", "day"]),
        ]

    def __str__(self) -> str:
        return f"{self.provider}/{self.day}/{self.subject_id or '?'}/{self.model}"

    @property
    def is_provisional(self) -> bool:
        return self.day > timezone.now().date() - timedelta(days=FINALITY_DAYS)


# ---------------------------------------------------------------------------
# Wiring a provider from its stored credential
# ---------------------------------------------------------------------------


def build_provider(connection: ConnectorConnection):
    """Instantiate a provider from the connection's key, creds and config.

    The provider is looked up via `base.get` so the same registry the UI and
    tests consult is the one that decides what a key means. Construction is
    delegated to a `from_config` classmethod on the provider class, so each
    vendor keeps its own constructor shape (an API key vs three AWS keys vs a
    service account) next to its own code.
    """
    cls = base.get(connection.provider)
    creds = connection.creds
    config = connection.config or {}
    maker = getattr(cls, "from_config", None)
    if maker is None:
        raise ProviderError(f"{cls.__name__} does not define from_config; cannot be built")
    return maker(tenant_id=connection.tenant_id, creds=creds, config=config)


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------


def _billing_mode(record: UsageRecord) -> str:
    # The mapping is explicit and total; anything we do not recognise is UNKNOWN
    # rather than a guess that would double-count an invoice or hide a seat.
    mode = record.billing_mode
    if mode == BillingMode.METERED:
        return ProviderBillingMode.METERED
    if mode == BillingMode.SUBSCRIPTION:
        return ProviderBillingMode.SUBSCRIPTION
    if mode == BillingMode.COMMITTED:
        return ProviderBillingMode.COMMITTED
    return ProviderBillingMode.UNKNOWN


def build_usage_row(tenant_id: int, record: UsageRecord) -> int:
    """Write one `UsageRecord` as a priced fact. Returns 1 when a row was written.

    The derived figure comes from our own dated price table, never the vendor's
    number (invariant 5): `cost_usd_vendor_micros` is stored purely as a
    reconciliation input.
    """
    tokens = {
        TokenType.INPUT: record.tokens.input,
        TokenType.OUTPUT: record.tokens.output,
        TokenType.CACHE_READ: record.tokens.cache_read,
        TokenType.CACHE_CREATION: record.tokens.cache_creation,
        TokenType.REASONING: record.tokens.reasoning,
    }
    provider = record.subject.namespace or "unknown"
    derived, missing = cost_micros(provider, record.model, tokens, record.day)

    with transaction.atomic():
        ProviderDay.objects.update_or_create(
            tenant_id=tenant_id,
            provider=provider,
            day=record.day,
            subject_id=record.subject.external_id,
            model=record.model,
            defaults={
                "subject_kind": record.subject.kind.value,
                "input_tokens": record.tokens.input,
                "output_tokens": record.tokens.output,
                "cache_read_tokens": record.tokens.cache_read,
                "cache_creation_tokens": record.tokens.cache_creation,
                "reasoning_tokens": record.tokens.reasoning,
                "billing_mode": _billing_mode(record),
                "cost_usd_vendor_micros": record.cost_vendor_micros,
                "cost_usd_derived_micros": derived,
                "derived_is_partial": bool(missing),
                "quantities": record.quantities,
                "dimensions": record.dimensions,
            },
        )
    return 1


def record_coverage(tenant_id: int, provider_namespace: str, day: date, subject_id: str) -> int:
    """A discovered agent (or machine) with no usage row still gets a fact.

    A deployment that costs nothing this window is a coverage fact, not an
    absence; writing a zeroed row makes "saw it, it was quiet" distinguishable
    from "never asked". Zero tokens, no model, unknown billing mode, and the
    derived cost is zero (not partial), because there is nothing to price.
    """
    with transaction.atomic():
        ProviderDay.objects.update_or_create(
            tenant_id=tenant_id,
            provider=provider_namespace,
            day=day,
            subject_id=subject_id,
            model="",
            defaults={
                "subject_kind": SubjectKind.AGENT.value,
                "billing_mode": ProviderBillingMode.UNKNOWN,
                "cost_usd_derived_micros": 0,
                "derived_is_partial": False,
            },
        )
    return 1


# ---------------------------------------------------------------------------
# The sync
# ---------------------------------------------------------------------------


def _resettle_window(end: date) -> tuple[date, date]:
    return end - timedelta(days=RESETTLE_DAYS), end


def sync_connection(connection: ConnectorConnection, *, now: date | None = None) -> dict:
    """Pull one provider's trailing window and store it.

    Standalone (not decorated) so tests can drive it without Celery; the task
    wrapper below fans it out. Errors are returned in the summary rather than
    raised here; the task catches them onto the connection.
    """
    end = now or date.today()
    start = end - timedelta(days=RESETTLE_DAYS)

    provider = build_provider(connection)
    namespace = getattr(provider, "namespace", "") or connection.provider

    discovered: Iterable = []
    if isinstance(provider, ManagedAgentProvider):
        discovered = list(provider.discover())
        records: Iterable[UsageRecord] = provider.fetch(Window(start, end), discovered)
    else:
        records = provider.fetch(Window(start, end))

    written = 0
    seen_subjects: set[str] = set()
    for record in records:
        written += build_usage_row(connection.tenant_id, record)
        seen_subjects.add(record.subject.external_id)

    # Coverage: every discovered subject that produced no usage row still exists.
    coverage = 0
    for agent in discovered:
        if agent.external_id not in seen_subjects:
            coverage += record_coverage(connection.tenant_id, namespace, end, agent.external_id)

    connection.touch()
    return {
        "rows": written,
        "coverage": coverage,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "provider": connection.provider,
    }


@shared_task(name="connectors.tasks.sync_connector")
def sync_connector(connection_id: int) -> dict:
    connection = ConnectorConnection.objects.filter(id=connection_id).first()
    if connection is None:
        return {"connection_id": connection_id, "status": "not_connected"}
    if not connection.enabled:
        return {"connection_id": connection_id, "status": "disabled"}

    try:
        result = sync_connection(connection)
    except (ProviderError, SecretUnavailable) as exc:
        # Recorded, never raised: a beat-driven task that retries on every vendor
        # hiccup turns one outage into a queue full of duplicated work.
        logger.warning("Generic sync failed for connection %s: %s", connection_id, exc)
        connection.record_error(str(exc))
        return {
            "connection_id": connection_id,
            "provider": connection.provider,
            "status": "error",
            "error": str(exc),
        }
    except Exception as exc:  # pragma: no cover - defensive net for vendor surprises
        logger.exception("Unexpected failure syncing connection %s", connection_id)
        connection.record_error(f"{type(exc).__name__}: {exc}")
        return {
            "connection_id": connection_id,
            "provider": connection.provider,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }

    return {"connection_id": connection_id, **result, "status": "ok"}


@shared_task(name="connectors.tasks.sync_all_connectors")
def sync_all_connectors() -> int:
    """Fan out one task per enabled connection.

    Fanning out matters for the same reason it does for Anthropic and LiteLLM: a
    slow or rate-limited vendor must not hold every other tenant's window open.
    """
    connection_ids = list(
        ConnectorConnection.objects.filter(enabled=True).values_list("id", flat=True)
    )
    for connection_id in connection_ids:
        sync_connector.delay(connection_id)
    return len(connection_ids)
