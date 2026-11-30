"""LiteLLM pull connector -- production agent spend, read from the gateway.

We read `/spend/logs/v2`; we never become the gateway. A gateway sits in someone
else's request path and is latency- and availability-critical, and the whole
hook design exists so we are not there.

`request_id` is LiteLLM's primary key, so re-polling an overlapping window is
idempotent by construction. Their `spend` is a mutable float and stays a
reconciliation input only; the displayed figure is derived from our own dated
pricing table.

Rows land as agent subjects (docs/subject-model.md): service, environment,
owning team and customer. Never repo, branch or pull request -- a production
agent has no working directory and no PR, and inventing those columns would
make an honest coverage number impossible.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx
from celery import shared_task
from django.db import models, transaction
from django.utils import timezone

from connectors import retry
from connectors.ratelimit import acquire
from connectors.retry import AuthFailed, ConnectorError, NotEntitled
from connectors.secrets import SecretUnavailable, decrypt, encrypt
from pricing.lookup import cost_micros
from pricing.models import TokenType
from tenants.models import Tenant
from vcs.matching import normalize_repo_key

logger = logging.getLogger(__name__)

SPEND_LOGS_PATH = "/spend/logs/v2"
# The endpoint accepts "YYYY-MM-DD HH:MM:SS" (or a bare date) and treats both
# bounds as inclusive, which is why overlapping windows repeat rows.
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

PAGE_SIZE = 1000  # documented maximum
MAX_PAGES = 5000

# LiteLLM writes a row when a request finishes, so a request in flight at poll
# time appears behind the high-water mark. Re-reading a window is free.
OVERLAP = timedelta(minutes=15)
INITIAL_BACKFILL = timedelta(days=7)

TARGET_RPM = 120

# Following OpenCost's vocabulary: measured, but carrying no attributing link.
UNALLOCATED = "__unallocated__"

# Keys we look for in spend_logs_metadata, then in `key:value` request tags.
SERVICE_KEYS = ("service", "service.name", "app")
ENVIRONMENT_KEYS = ("environment", "env", "deployment.environment")

# Declared, not inferred (clickhouse/migrations/0027's header): an agent has no
# git working directory to read a remote from, so whoever ran the request has
# to say what it was for. Namespaced under `tokenomics.` so a tenant's own tags never
# collide with it by accident.
REPO_KEY_KEYS = ("tokenomics.repo_key",)
PR_NUMBER_KEYS = ("tokenomics.pr_number",)


# ---------------------------------------------------------------------------
# Stored state
# ---------------------------------------------------------------------------
# These models live here rather than in connectors/models.py so the connector is
# one readable file; connectors/apps.py imports the module so they register.


class LiteLLMConnection(models.Model):
    """One tenant's LiteLLM proxy."""

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="litellm")

    base_url = models.CharField(max_length=500)
    # The master key opens every tenant's spend log on that proxy, so it is
    # encrypted at rest like any other vendor credential.
    master_key_encrypted = models.BinaryField(null=True, blank=True)

    enabled = models.BooleanField(default=True)

    # High-water mark on startTime. Every poll re-reads OVERLAP behind it.
    polled_through = models.DateTimeField(null=True, blank=True)

    last_error = models.TextField(blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "connectors"

    def __str__(self) -> str:
        return f"litellm@{self.base_url}"

    def set_master_key(self, raw: str) -> None:
        self.master_key_encrypted = encrypt(raw)

    @property
    def master_key(self) -> str:
        return decrypt(self.master_key_encrypted)

    def touch(self, through: datetime) -> None:
        self.polled_through = through
        self.synced_at = timezone.now()
        self.last_error = ""
        self.last_error_at = None
        self.save(update_fields=["polled_through", "synced_at", "last_error", "last_error_at"])

    def record_error(self, message: str) -> None:
        self.last_error = message[:2000]
        self.last_error_at = timezone.now()
        self.save(update_fields=["last_error", "last_error_at"])


class OwnershipConfidence(models.TextChoices):
    """How sure we are which team owns the subject. Never a confidence in the
    spend itself -- an agent request either carried an identity or it did not."""

    EXACT = "exact", "Declared"
    INFERRED_STRONG = "inferred_strong", "Inferred (strong)"
    INFERRED_WEAK = "inferred_weak", "Inferred (weak)"
    UNKNOWN = "unknown", "Unknown"


class AgentSpendRow(models.Model):
    """One LiteLLM request, as an agent-subject fact.

    Deliberately carries no repo, branch or pull-request column.
    """

    SUBJECT_TYPE = "agent"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="litellm_spend")
    # LiteLLM's primary key. Ours too, so an overlapping window is a no-op.
    request_id = models.CharField(max_length=255)

    subject_type = models.CharField(max_length=16, default=SUBJECT_TYPE)
    subject_id = models.CharField(max_length=255, default=UNALLOCATED)
    # Binary, and honestly so: the remedy for a low number is instrumentation.
    identity_coverage = models.BooleanField(default=False)
    ownership_confidence = models.CharField(
        max_length=16, choices=OwnershipConfidence.choices, default=OwnershipConfidence.UNKNOWN
    )

    service = models.CharField(max_length=200, blank=True)
    environment = models.CharField(max_length=100, blank=True)
    team_external_id = models.CharField(max_length=200, blank=True)
    organization_external_id = models.CharField(max_length=200, blank=True)
    customer = models.CharField(max_length=320, blank=True)
    virtual_key = models.CharField(max_length=255, blank=True)
    end_user_id = models.CharField(max_length=320, blank=True)

    # Declared by the `tokenomics.repo_key`/`tokenomics.pr_number` request-metadata tags,
    # never inferred -- see clickhouse/migrations/0027. `repo_key` is already
    # normalised (`normalize_repo_key`) by the time it lands here; blank means
    # undeclared, which `analytics.queries.spend_flow` renders as
    # `__unallocated__`, not as a guess.
    repo_key = models.CharField(max_length=512, blank=True, default="")
    pr_number = models.PositiveIntegerField(default=0)

    provider = models.CharField(max_length=64, blank=True)
    model = models.CharField(max_length=200, blank=True)
    api_base = models.CharField(max_length=500, blank=True)
    call_type = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=32, blank=True)
    session_id = models.CharField(max_length=255, blank=True)
    cache_hit = models.BooleanField(default=False)

    prompt_tokens = models.BigIntegerField(default=0)
    completion_tokens = models.BigIntegerField(default=0)
    total_tokens = models.BigIntegerField(default=0)

    # Ours, from our own pricing table. Integer micros, never a float.
    cost_usd_derived_micros = models.BigIntegerField(default=0)
    derived_is_partial = models.BooleanField(default=False)
    # Theirs. Reconciliation input, never the displayed figure.
    cost_usd_vendor_micros = models.BigIntegerField(null=True, blank=True)

    request_tags = models.JSONField(default=list, blank=True)

    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(auto_now=True)

    # The mirror's watermark. Null means "never copied to ClickHouse". Set
    # once the row lands there and never touched again -- fact_api_request is
    # a plain MergeTree until migration 0025 makes it a ReplacingMergeTree, so
    # a mirror keyed on a time window (the session-interval pattern) would
    # double-count a row every time an overlapping poll window re-touches it.
    # A per-row flag is exactly-once regardless of the fact table's engine.
    mirrored_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        app_label = "connectors"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "request_id"], name="connectors_litellm_request_unique"
            )
        ]
        indexes = [
            models.Index(fields=["tenant", "started_at"]),
            models.Index(fields=["tenant", "subject_id", "started_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.subject_id}/{self.request_id}"

    @property
    def delta_micros(self) -> int | None:
        if self.cost_usd_vendor_micros is None:
            return None
        return self.cost_usd_derived_micros - self.cost_usd_vendor_micros


# ---------------------------------------------------------------------------
# Reading the gateway
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpendLog:
    """One `LiteLLM_SpendLogs` row, as returned by /spend/logs/v2."""

    request_id: str
    started_at: datetime
    ended_at: datetime | None
    model: str
    provider: str
    api_base: str
    call_type: str
    status: str
    session_id: str
    agent_id: str
    team_id: str
    organization_id: str
    user: str
    end_user: str
    api_key: str
    cache_hit: bool
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    spend: str
    request_tags: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)

    @property
    def day(self) -> date:
        return self.started_at.date()


def fetch_spend_logs(
    base_url: str,
    master_key: str,
    start: datetime,
    end: datetime,
    *,
    tenant_id: int | None = None,
    page_size: int = PAGE_SIZE,
    timeout: float = 30.0,
) -> Iterator[SpendLog]:
    """Yield every row whose startTime falls in [start, end], following pages."""
    url = base_url.rstrip("/") + SPEND_LOGS_PATH
    headers = {"Authorization": f"Bearer {master_key}"}
    params = {
        "start_date": _stamp(start),
        "end_date": _stamp(end),
        "page_size": page_size,
        # Ascending, so a truncated run still has a contiguous prefix.
        "sort_by": "startTime",
        "sort_order": "asc",
    }

    with httpx.Client(timeout=timeout) as http:
        for page in range(1, MAX_PAGES + 1):
            if tenant_id is not None:
                acquire(f"litellm:{tenant_id}", rate_per_second=TARGET_RPM / 60, burst=10)

            response = retry.get(http, url, params={**params, "page": page}, headers=headers)
            _raise_for_status(response)
            rows = response.json().get("data") or []

            yield from (parse(row) for row in rows)

            # `total` is capped by the proxy, so a short page is the only
            # trustworthy end-of-results signal.
            if len(rows) < page_size:
                return

    logger.warning("LiteLLM spend log paging hit MAX_PAGES; window may be truncated")


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        raise AuthFailed(f"LiteLLM rejected the master key ({response.status_code})")
    if response.status_code == 404:
        raise NotEntitled(f"{SPEND_LOGS_PATH} not available on this LiteLLM proxy")
    if response.status_code >= 400:
        raise ConnectorError(f"{response.status_code} from {response.request.url}")


def parse(row: dict) -> SpendLog:
    metadata = row.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    return SpendLog(
        request_id=str(row.get("request_id") or ""),
        started_at=_timestamp(row.get("startTime")),
        ended_at=_timestamp(row.get("endTime"), default=None),
        model=str(row.get("model") or ""),
        provider=str(row.get("custom_llm_provider") or ""),
        api_base=str(row.get("api_base") or ""),
        call_type=str(row.get("call_type") or ""),
        status=str(row.get("status") or ""),
        session_id=str(row.get("session_id") or ""),
        agent_id=str(row.get("agent_id") or ""),
        team_id=str(row.get("team_id") or ""),
        organization_id=str(row.get("organization_id") or ""),
        user=str(row.get("user") or ""),
        end_user=str(row.get("end_user") or ""),
        api_key=str(row.get("api_key") or ""),
        cache_hit=_flag(row.get("cache_hit")),
        prompt_tokens=_int(row.get("prompt_tokens")),
        completion_tokens=_int(row.get("completion_tokens")),
        total_tokens=_int(row.get("total_tokens")),
        # Kept as text: their column is a float and must not become one here.
        spend=str(row.get("spend")) if row.get("spend") is not None else "",
        request_tags=_tags(row.get("request_tags")),
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# Mapping onto the agent subject
# ---------------------------------------------------------------------------


def subject_id(log: SpendLog) -> str:
    """The declared name of the thing that spent the money.

    LiteLLM's hierarchy is Organization > Project > Team > User > VirtualKey,
    with Tag and EndUser orthogonal to it. Only the first rung that names a
    deployed agent is a subject; everything else is a dimension on the row.
    """
    return log.agent_id or log.team_id or UNALLOCATED


def _repo_key(custom: dict, tags: dict) -> str:
    """The declared repo, normalised server-side -- no second normaliser.

    A malformed or unparseable tag normalises to '', the same
    `__unallocated__`-bound state as never sending the tag at all: an honest
    "measured, no attributing link" beats guessing at a value that failed to
    parse as a remote.
    """
    raw = _first(custom, tags, REPO_KEY_KEYS)
    if not raw:
        return ""
    return normalize_repo_key(raw) or ""


def _pr_number(custom: dict, tags: dict) -> int:
    return _int(_first(custom, tags, PR_NUMBER_KEYS))


def dimensions(log: SpendLog) -> dict:
    custom = log.metadata.get("spend_logs_metadata")
    custom = custom if isinstance(custom, dict) else {}
    tags = _tag_map(log.request_tags)

    return {
        "service": _first(custom, tags, SERVICE_KEYS),
        "environment": _first(custom, tags, ENVIRONMENT_KEYS),
        "team_external_id": log.team_id,
        "organization_external_id": log.organization_id,
        # LiteLLM's EndUser is a customer, not a person we report on.
        "customer": log.end_user,
        "virtual_key": log.api_key,
        "end_user_id": log.user,
        "repo_key": _repo_key(custom, tags),
        "pr_number": _pr_number(custom, tags),
    }


def derive_cost(log: SpendLog) -> tuple[int, bool]:
    """Our cost, from our own pricing table.

    LiteLLM's `prompt_tokens` does not separate cache reads, so a
    cache-heavy workload is priced at the full input rate here. That
    overstates rather than understates, and it is visible in the delta
    against their `spend`.
    """
    tokens = {
        TokenType.INPUT: log.prompt_tokens,
        TokenType.OUTPUT: log.completion_tokens,
    }
    micros, missing = cost_micros(log.provider or "unknown", log.model, tokens, log.day)
    return micros, bool(missing)


def spend_to_micros(amount: str | float | int | None) -> int | None:
    """Their float dollars to integer micros. Decimal, never float."""
    if amount in (None, ""):
        return None
    try:
        return int((Decimal(str(amount)) * 1_000_000).to_integral_value(ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        logger.warning("Unparseable LiteLLM spend %r, treating as absent", amount)
        return None


def store(tenant_id: int, log: SpendLog) -> bool:
    """Write one row. True when it was new."""
    derived, partial = derive_cost(log)

    with transaction.atomic():
        _, created = AgentSpendRow.objects.update_or_create(
            tenant_id=tenant_id,
            request_id=log.request_id,
            defaults={
                "subject_type": AgentSpendRow.SUBJECT_TYPE,
                "subject_id": subject_id(log),
                "identity_coverage": bool(log.agent_id or log.team_id),
                "ownership_confidence": (
                    OwnershipConfidence.EXACT if log.team_id else OwnershipConfidence.UNKNOWN
                ),
                "provider": log.provider,
                "model": log.model,
                "api_base": log.api_base,
                "call_type": log.call_type,
                "status": log.status,
                "session_id": log.session_id,
                "cache_hit": log.cache_hit,
                "prompt_tokens": log.prompt_tokens,
                "completion_tokens": log.completion_tokens,
                "total_tokens": log.total_tokens,
                "cost_usd_derived_micros": derived,
                "derived_is_partial": partial,
                "cost_usd_vendor_micros": spend_to_micros(log.spend),
                "request_tags": log.request_tags,
                "started_at": log.started_at,
                "ended_at": log.ended_at,
                **dimensions(log),
            },
        )
    return created


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------


def poll(connection: LiteLLMConnection, *, now: datetime | None = None) -> dict:
    """Read one incremental window and store it."""
    now = now or timezone.now()
    start = (
        connection.polled_through - OVERLAP if connection.polled_through else now - INITIAL_BACKFILL
    )

    seen = written = 0
    for log in fetch_spend_logs(
        connection.base_url,
        connection.master_key,
        start,
        now,
        tenant_id=connection.tenant_id,
    ):
        if not log.request_id:
            continue
        seen += 1
        written += store(connection.tenant_id, log)

    connection.touch(now)
    return {
        "seen": seen,
        "written": written,
        "from": start.isoformat(),
        "to": now.isoformat(),
    }


@shared_task(name="connectors.litellm.poll_tenant")
def poll_tenant(tenant_id: int) -> dict:
    connection = LiteLLMConnection.objects.filter(tenant_id=tenant_id, enabled=True).first()
    if connection is None:
        return {"tenant_id": tenant_id, "status": "not_connected"}

    try:
        result = poll(connection)
    except (ConnectorError, SecretUnavailable, httpx.HTTPError) as exc:
        # Recorded, not raised: a beat-driven task that retries on every hiccup
        # turns one outage into a queue full of duplicated work.
        logger.warning("LiteLLM poll failed for tenant %s: %s", tenant_id, exc)
        connection.record_error(str(exc))
        return {"tenant_id": tenant_id, "status": "error", "error": str(exc)}

    return {"tenant_id": tenant_id, "status": "ok", **result}


@shared_task(name="connectors.litellm.poll_all_tenants")
def poll_all_tenants() -> int:
    tenant_ids = list(
        LiteLLMConnection.objects.filter(enabled=True).values_list("tenant_id", flat=True)
    )
    for tenant_id in tenant_ids:
        poll_tenant.delay(tenant_id)
    return len(tenant_ids)


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(DATE_FORMAT)


def _timestamp(value, default: datetime | None = None) -> datetime | None:
    if not value:
        return default
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return default
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _flag(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _tags(value) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


def _tag_map(tags: list[str]) -> dict[str, str]:
    pairs = {}
    for tag in tags:
        name, sep, value = tag.partition(":")
        if sep:
            pairs[name.strip().lower()] = value.strip()
    return pairs


def _first(custom: dict, tags: dict, names: tuple[str, ...]) -> str:
    for name in names:
        for source in (custom, tags):
            value = source.get(name)
            if value:
                return str(value)
    return ""
