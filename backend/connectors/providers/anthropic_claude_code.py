"""Anthropic's Claude Code usage report, as a UsageProvider.

`GET /v1/organizations/usage_report/claude_code` is the only vendor surface that
reports Claude Code per person, per model, per day, and says which plan that
person is on. That last field is what makes seat utilisation answerable:
`customer_type` distinguishes an API customer (metered, real money) from a
subscription customer (a seat that is already paid for, whose token usage is
notional). See BillingMode.

Two limits worth knowing before trusting a number from here:

  * It reports one day per call, so a backfill is one request per day plus
    pagination, not a range query.
  * `estimated_cost` is Anthropic's own estimate. It is kept as the vendor
    figure for reconciliation and is never displayed (invariant 5).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import date, timedelta

import httpx

from connectors import retry
from connectors.base import (
    BillingMode,
    Capability,
    CredentialError,
    ProbeResult,
    RateLimited,
    SubjectKind,
    SubjectRef,
    TokenCounts,
    UsageProvider,
    UsageRecord,
    Window,
)
from connectors.ratelimit import acquire

BASE_URL = "https://api.anthropic.com/v1/organizations/usage_report/claude_code"
API_VERSION = "2023-06-01"
PAGE_SIZE = 1000
TARGET_RPM = 50


class AnthropicClaudeCodeProvider(UsageProvider):
    key = "anthropic_claude_code"
    display_name = "Anthropic — Claude Code usage"
    namespace = "anthropic"
    capabilities = frozenset(
        {
            Capability.PER_SUBJECT_USAGE,
            Capability.PER_MODEL,
            Capability.TOOL_OUTCOMES,
            Capability.BILLING_MODE,
            # Per-subject cost is absent by design: the vendor's own cost report
            # groups only by description and workspace, never by account. Our
            # per-person figure is therefore always derived, and claiming
            # otherwise here would put a wrong number in an invoice column.
        }
    )
    # The endpoint takes a single date, so chunking is per day.
    max_window_days = 1

    def __init__(self, admin_key: str, *, tenant_id: int | None = None, timeout: float = 30.0):
        self.admin_key = admin_key
        self.tenant_id = tenant_id
        self.timeout = timeout

    # -- transport ---------------------------------------------------------

    @property
    def _headers(self) -> dict[str, str]:
        return {"anthropic-version": API_VERSION, "x-api-key": self.admin_key}

    def _pages(self, http: httpx.Client, day: date) -> Iterator[dict]:
        page: str | None = None
        while True:
            if self.tenant_id is not None:
                acquire(
                    f"anthropic:claude_code:{self.tenant_id}",
                    rate_per_second=TARGET_RPM / 60,
                    burst=10,
                )
            params: dict[str, object] = {"starting_at": day.isoformat(), "limit": PAGE_SIZE}
            if page:
                params["page"] = page

            response = retry.get(http, BASE_URL, params=params, headers=self._headers)
            if response.status_code in (401, 403):
                raise CredentialError(
                    "Claude Code usage report rejected the key. It needs an "
                    "Admin API key (sk-ant-admin...), not a regular API key."
                )
            if response.status_code == 429:
                raise RateLimited(int(response.headers.get("retry-after", 60)))
            response.raise_for_status()

            body = response.json()
            yield from body.get("data", [])

            if not body.get("has_more"):
                return
            page = body.get("next_page")
            if not page:
                return

    # -- contract ----------------------------------------------------------

    def probe(self) -> ProbeResult:
        yesterday = date.today() - timedelta(days=1)
        try:
            with httpx.Client(timeout=self.timeout) as http:
                rows = list(self._pages(http, yesterday))
        except CredentialError as exc:
            return ProbeResult(ok=False, hint=str(exc))
        except RateLimited:
            # Rate limited means authenticated. Reporting a failure here would
            # send an admin to rotate a key that works.
            return ProbeResult(ok=True, hint="Rate limited while probing; the key is valid.")
        except httpx.HTTPError as exc:
            return ProbeResult(ok=False, hint=f"Could not reach the Admin API: {exc}")

        if not rows:
            return ProbeResult(
                ok=True,
                hint="The key works, but nobody used Claude Code yesterday.",
                detail={"rows": "0"},
            )
        return ProbeResult(ok=True, detail={"rows": str(len(rows)), "day": yesterday.isoformat()})

    def fetch(self, window: Window) -> Iterable[UsageRecord]:
        with httpx.Client(timeout=self.timeout) as http:
            for chunk in self.windows(window):
                for row in self._pages(http, chunk.start):
                    yield from _records(chunk.start, row)


# -- parsing ---------------------------------------------------------------


def _subject(actor: dict) -> SubjectRef:
    """A human or an API key, kept apart.

    An api_actor is CI or a script. Filing it under a person would invent a
    developer who does not exist and inflate that team's per-head spend.
    """
    if actor.get("type") == "user_actor":
        email = (actor.get("email_address") or "").strip().lower()
        return SubjectRef(
            kind=SubjectKind.PERSON,
            external_id=email or "__unassigned__",
            namespace="anthropic",
            display_name=email,
        )
    name = (actor.get("api_key_name") or "").strip()
    return SubjectRef(
        kind=SubjectKind.MACHINE,
        external_id=name or "__unassigned__",
        namespace="anthropic",
        display_name=name,
    )


def _billing_mode(row: dict) -> BillingMode:
    """`customer_type` is the seat question, answered by the vendor.

    'subscription' means a Pro/Team/Enterprise seat already covers these tokens,
    so pricing them yields a comparison figure rather than an invoice line.
    """
    match row.get("customer_type"):
        case "api":
            return BillingMode.METERED
        case "subscription":
            return BillingMode.SUBSCRIPTION
        case _:
            return BillingMode.UNKNOWN


def _records(day: date, row: dict) -> Iterator[UsageRecord]:
    subject = _subject(row.get("actor") or {})
    mode = _billing_mode(row)

    dimensions = {
        "is_remote": str(bool(row.get("is_remote"))).lower(),
        "terminal_type": row.get("terminal_type") or "",
        "organization_id": row.get("organization_id") or "",
    }
    if row.get("subscription_type"):
        dimensions["subscription_type"] = row["subscription_type"]

    for entry in row.get("model_breakdown") or []:
        tokens = entry.get("tokens") or {}
        cost = entry.get("estimated_cost") or {}
        yield UsageRecord(
            day=day,
            subject=subject,
            model=entry.get("model") or "",
            tokens=TokenCounts(
                input=int(tokens.get("input") or 0),
                output=int(tokens.get("output") or 0),
                cache_read=int(tokens.get("cache_read") or 0),
                cache_creation=int(tokens.get("cache_creation") or 0),
            ),
            billing_mode=mode,
            # Minor units (cents) to micros. Kept as the vendor figure only.
            cost_vendor_micros=_cents_to_micros(cost.get("amount")),
            dimensions=dimensions,
        )


def _cents_to_micros(amount: object) -> int | None:
    if amount is None:
        return None
    try:
        return round(float(amount) * 10_000)
    except (TypeError, ValueError):
        return None
