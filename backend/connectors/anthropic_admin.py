"""Anthropic Admin API connector -- the zero-touch ingestion channel.

GET /v1/organizations/usage_report/claude_code returns daily aggregated Claude
Code metrics per actor: sessions, lines added/removed, commits, pull requests,
per-model token counts and estimated cost, and tool accept/reject ratios.

Why this matters to the product:

  * Onboarding. One admin key from the customer produces a populated dashboard
    the same afternoon, with nothing installed on any developer machine. The
    OTel rollout can then happen at whatever pace their IT department moves.
  * Reconciliation. The CLI's `cost_usd` is a client-side estimate computed from
    a price table bundled at build time, and Anthropic documents it as
    non-authoritative. This endpoint is server-side. Where the two disagree we
    trust this one and show the delta.
  * Coverage. It sees every session in the org, including developers who never
    got the managed settings. That difference is itself a useful number.

What it cannot do, which is the entire reason the OTel + hook path exists:
daily buckets only, no repo, no branch, no PR, no session identity, no timing.
It can tell you a developer opened four PRs; it cannot tell you what they cost.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx

from connectors import retry
from connectors.ratelimit import acquire
from connectors.retry import AuthFailed, ConnectorError, NotEntitled

logger = logging.getLogger(__name__)

BASE_URL = "https://api.anthropic.com/v1/organizations/usage_report/claude_code"
API_VERSION = "2023-06-01"
PAGE_SIZE = 1000  # documented maximum

# The endpoint returns one UTC day per request, so a backfill is one call per
# day per page. Anthropic aggregates a day some hours after it closes, so
# re-pulling the last few days catches late arrivals.
RESETTLE_DAYS = 3

# No rate limit is documented for this endpoint, which is not the same as there
# being none. Paced well below anything plausible.
TARGET_RPM = 30


@dataclass(frozen=True)
class ModelUsage:
    model: str
    input_tokens: int
    output_tokens: int
    cache_read: int
    cache_creation: int
    # Returned in minor units (cents for USD). Kept as integer micros
    # internally to match the ClickHouse fact table and avoid float drift.
    cost_usd_micros: int


@dataclass(frozen=True)
class ActorDay:
    day: date
    actor_email: str | None
    actor_api_key_name: str | None
    organization_id: str
    customer_type: str
    subscription_type: str | None
    is_remote: bool
    terminal_type: str
    sessions: int
    lines_added: int
    lines_removed: int
    commits: int
    pull_requests: int
    models: list[ModelUsage]
    tool_actions: dict[str, dict[str, int]]

    @property
    def cost_usd_micros(self) -> int:
        return sum(model.cost_usd_micros for model in self.models)


def fetch_day(
    admin_key: str, day: date, *, tenant_id: int | None = None, timeout: float = 30.0
) -> list[ActorDay]:
    """Pull every actor record for one UTC day, following pagination."""
    results: list[ActorDay] = []
    page: str | None = None
    headers = {"anthropic-version": API_VERSION, "x-api-key": admin_key}

    with httpx.Client(timeout=timeout) as http:
        while True:
            if tenant_id is not None:
                acquire(
                    f"anthropic:admin:{tenant_id}",
                    rate_per_second=TARGET_RPM / 60,
                    burst=10,
                )
            params: dict[str, object] = {"starting_at": day.isoformat(), "limit": PAGE_SIZE}
            if page:
                params["page"] = page

            response = retry.get(http, BASE_URL, params=params, headers=headers)
            _raise_for_status(response)
            body = response.json()

            results.extend(_parse(record) for record in body.get("data", []))

            if not body.get("has_more"):
                break
            page = body.get("next_page")
            if not page:
                break

    return results


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        raise AuthFailed(f"Admin API rejected the key ({response.status_code})")
    if response.status_code == 404:
        raise NotEntitled("Admin API usage report not available for this organisation")
    if response.status_code >= 400:
        raise ConnectorError(f"{response.status_code} from {response.request.url}")


def cents_to_micros(amount: str | int | float | None) -> int:
    """`estimated_cost.amount` is in cents. 1 cent = 10_000 micros.

    Decimal, never float: `0.07 * 10_000` is 699.9999999999999.
    """
    if amount in (None, ""):
        return 0
    try:
        return int((Decimal(str(amount)) * 10_000).to_integral_value(ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        logger.warning("Unparseable estimated_cost amount %r, treating as zero", amount)
        return 0


def _parse(record: dict) -> ActorDay:
    actor = record.get("actor") or {}
    core = record.get("core_metrics") or {}
    lines = core.get("lines_of_code") or {}

    return ActorDay(
        day=date.fromisoformat(record["date"][:10]),
        # An actor is either a human (OAuth) or a named API key (CI, service
        # accounts). Both are real Claude Code usage, but only the first should
        # ever appear in a per-developer view.
        actor_email=actor.get("email_address"),
        actor_api_key_name=actor.get("api_key_name"),
        organization_id=record.get("organization_id", ""),
        customer_type=record.get("customer_type", ""),
        subscription_type=record.get("subscription_type"),
        is_remote=bool(record.get("is_remote")),
        terminal_type=record.get("terminal_type", ""),
        sessions=core.get("num_sessions", 0),
        lines_added=lines.get("added", 0),
        lines_removed=lines.get("removed", 0),
        commits=core.get("commits_by_claude_code", 0),
        pull_requests=core.get("pull_requests_by_claude_code", 0),
        models=[
            ModelUsage(
                model=entry.get("model", ""),
                input_tokens=(entry.get("tokens") or {}).get("input", 0),
                output_tokens=(entry.get("tokens") or {}).get("output", 0),
                cache_read=(entry.get("tokens") or {}).get("cache_read", 0),
                cache_creation=(entry.get("tokens") or {}).get("cache_creation", 0),
                cost_usd_micros=cents_to_micros((entry.get("estimated_cost") or {}).get("amount")),
            )
            for entry in record.get("model_breakdown") or []
        ],
        tool_actions=record.get("tool_actions") or {},
    )


def sync_range(admin_key: str, start: date, end: date, *, tenant_id: int | None = None):
    """Yield every actor-day in an inclusive range.

    Callers should re-sync the trailing RESETTLE_DAYS on each run: Anthropic
    finalises a day some hours after it closes, and a single pull at midnight
    will systematically undercount.
    """
    current = start
    while current <= end:
        try:
            yield from fetch_day(admin_key, current, tenant_id=tenant_id)
        except (AuthFailed, NotEntitled):
            # A credential or entitlement problem will not fix itself on the
            # next day; failing fast lets the caller fall back to Enterprise.
            raise
        except (ConnectorError, httpx.HTTPError) as exc:
            # One bad day must not abort a 90-day backfill; record and continue.
            logger.warning("Admin API sync failed for %s: %s", current, exc)
        current += timedelta(days=1)


def probe(admin_key: str, *, tenant_id: int | None = None, days: int = 7) -> bool:
    """True when the key works AND returns data.

    Subscription and OAuth-seat organisations authenticate fine here and then
    return an empty list forever, which is indistinguishable from a quiet week
    unless you look at a window.
    """
    today = date.today()
    for offset in range(1, days + 1):
        if fetch_day(admin_key, today - timedelta(days=offset), tenant_id=tenant_id):
            return True
    return False
