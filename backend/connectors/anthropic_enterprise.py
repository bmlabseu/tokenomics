"""Claude Enterprise Analytics API connector.

`user_cost_report` is the only authoritative source of per-user Claude Code
dollars. Enterprise plans only, and it needs an Analytics API key with the
`read:analytics` scope -- an Admin key will not open it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx

from connectors import retry
from connectors.ratelimit import acquire
from connectors.retry import AuthFailed, ConnectorError, NotEntitled

logger = logging.getLogger(__name__)

BASE_URL = "https://api.anthropic.com/v1/organizations/analytics"
API_VERSION = "2023-06-01"

PAGE_SIZE = 1000
MAX_RANGE_DAYS = 31

# Nothing exists before this. Requesting earlier wastes the org's shared quota
# and returns an empty window that looks like a gap in the data.
DATA_FLOOR = date(2026, 1, 1)

# The documented ceiling is 60 requests/minute per organisation, shared across
# every analytics endpoint and every key that organisation holds. We target a
# third of it so a backfill cannot starve the scheduled syncs.
TARGET_RPM = 20
_BURST = 5

# Cost figures are revised for up to 30 days, so a trailing re-pull of this
# length is the only way the numbers ever settle.
COST_REVISION_DAYS = 30


class CursorExpired(ConnectorError):
    """HTTP 410: the data refreshed mid-pagination and the cursor is void."""


@dataclass(frozen=True)
class CostRow:
    day: date
    actor_key: str
    actor_type: str
    model: str
    cost_usd_micros: int
    data_refreshed_at: datetime | None


@dataclass(frozen=True)
class UsageRow:
    day: date
    actor_key: str
    actor_type: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_5m_tokens: int
    cache_creation_1h_tokens: int
    data_refreshed_at: datetime | None

    @property
    def cache_creation_tokens(self) -> int:
        return self.cache_creation_5m_tokens + self.cache_creation_1h_tokens


def user_cost_report(
    api_key: str,
    tenant_id: int,
    start: date,
    end: date,
    *,
    group_by: Sequence[str] = ("model",),
    timeout: float = 60.0,
) -> list[CostRow]:
    """Authoritative Claude Code dollars per user per day."""
    rows: list[CostRow] = []
    for window_start, window_end in date_windows(start, end):
        records, refreshed = _fetch_all(
            api_key,
            tenant_id,
            "user_cost_report",
            window_start,
            window_end,
            group_by,
            timeout,
        )
        rows.extend(_cost_row(record, refreshed, window_start) for record in records)
    return rows


def user_usage_report(
    api_key: str,
    tenant_id: int,
    start: date,
    end: date,
    *,
    group_by: Sequence[str] = ("model",),
    timeout: float = 60.0,
) -> list[UsageRow]:
    rows: list[UsageRow] = []
    for window_start, window_end in date_windows(start, end):
        records, refreshed = _fetch_all(
            api_key,
            tenant_id,
            "user_usage_report",
            window_start,
            window_end,
            group_by,
            timeout,
        )
        rows.extend(_usage_row(record, refreshed, window_start) for record in records)
    return rows


def date_windows(start: date, end: date) -> Iterator[tuple[date, date]]:
    """Split an inclusive range into windows the API will accept."""
    current = max(start, DATA_FLOOR)
    while current <= end:
        stop = min(current + timedelta(days=MAX_RANGE_DAYS - 1), end)
        yield current, stop
        current = stop + timedelta(days=1)


def _fetch_all(
    api_key: str,
    tenant_id: int,
    endpoint: str,
    start: date,
    end: date,
    group_by: Sequence[str],
    timeout: float,
) -> tuple[list[dict], datetime | None]:
    """Every record for one window, restarting pagination if a cursor expires."""
    url = f"{BASE_URL}/{endpoint}"
    base_params = [
        # RFC 3339, and ending_at is exclusive -- hence the day after `end`.
        ("starting_at", f"{start.isoformat()}T00:00:00Z"),
        ("ending_at", f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z"),
        ("bucket_width", "1d"),
        ("products[]", "claude_code"),
        ("limit", str(PAGE_SIZE)),
        *[("group_by[]", field) for field in group_by],
    ]
    headers = {"anthropic-version": API_VERSION, "x-api-key": api_key}

    # A 410 voids every page already read, not just the next one, so the whole
    # window is collected and restarted rather than streamed.
    for attempt in range(3):
        try:
            return _one_pass(url, base_params, headers, tenant_id, timeout)
        except CursorExpired:
            logger.info("Analytics cursor expired for %s %s..%s, restarting", endpoint, start, end)
            if attempt == 2:
                raise
    raise ConnectorError(f"{endpoint}: pagination never completed")


def _one_pass(
    url: str,
    base_params: list[tuple[str, str]],
    headers: dict[str, str],
    tenant_id: int,
    timeout: float,
) -> tuple[list[dict], datetime | None]:
    records: list[dict] = []
    refreshed: datetime | None = None
    page: str | None = None

    with httpx.Client(timeout=timeout) as http:
        while True:
            acquire(
                f"anthropic:analytics:{tenant_id}",
                rate_per_second=TARGET_RPM / 60,
                burst=_BURST,
            )
            params = base_params + ([("page", page)] if page else [])
            response = retry.get(http, url, params=params, headers=headers)

            if response.status_code == 410:
                raise CursorExpired(url)
            _raise_for_status(response)

            body = response.json()
            # Buckets past this watermark are incomplete, and it is null when no
            # export covers the range at all -- in which case every bucket is empty.
            refreshed = _parse_timestamp(body.get("data_refreshed_at")) or refreshed
            records.extend(_flatten(body.get("data") or []))

            if not body.get("has_more"):
                break
            page = body.get("next_page")
            if not page:
                break

    return records, refreshed


def _flatten(data: list[dict]) -> Iterator[dict]:
    """Yield leaf rows, carrying the bucket's start date down onto each.

    Bucketed endpoints nest rows under `results`; flat ones do not.
    """
    for entry in data:
        results = entry.get("results")
        if results is None:
            yield entry
            continue
        bucket_start = entry.get("starting_at") or entry.get("starting_date")
        for row in results:
            yield {"starting_at": bucket_start, **row}


def _cost_row(record: dict, refreshed: datetime | None, fallback: date) -> CostRow:
    actor_key, actor_type = _actor(record)
    return CostRow(
        day=_parse_day(record, fallback),
        actor_key=actor_key,
        actor_type=actor_type,
        model=record.get("model") or "",
        # `amount` is post-discount and pre-credit; `list_amount` is list price.
        cost_usd_micros=cents_to_micros(record.get("amount")),
        data_refreshed_at=refreshed,
    )


def _usage_row(record: dict, refreshed: datetime | None, fallback: date) -> UsageRow:
    actor_key, actor_type = _actor(record)
    creation = record.get("cache_creation") or {}
    return UsageRow(
        day=_parse_day(record, fallback),
        actor_key=actor_key,
        actor_type=actor_type,
        model=record.get("model") or "",
        input_tokens=int(record.get("uncached_input_tokens") or 0),
        output_tokens=int(record.get("output_tokens") or 0),
        cache_read_tokens=int(record.get("cache_read_input_tokens") or 0),
        cache_creation_5m_tokens=int(creation.get("ephemeral_5m_input_tokens") or 0),
        cache_creation_1h_tokens=int(creation.get("ephemeral_1h_input_tokens") or 0),
        data_refreshed_at=refreshed,
    )


def cents_to_micros(amount: str | int | float | None) -> int:
    """Amounts are decimal strings in fractional cents. 1 cent = 10_000 micros.

    Decimal, never float: these run to millions of dollars, and binary floats
    lose cents there.
    """
    if amount in (None, ""):
        return 0
    try:
        return int((Decimal(str(amount)) * 10_000).to_integral_value(ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        logger.warning("Unparseable analytics amount %r, treating as zero", amount)
        return 0


def _actor(record: dict) -> tuple[str, str]:
    """Prefer the email, but fall back to the user id: it is always present.

    An actor with no email still has real spend attached, and dropping it would
    understate the org total rather than merely lose a label.
    """
    actor = record.get("actor") or {}
    if actor.get("email"):
        return actor["email"], "user"
    if actor.get("api_key_name"):
        return actor["api_key_name"], "api_key"
    return actor.get("user_id") or "", "user"


def _parse_day(record: dict, fallback: date) -> date:
    raw = record.get("starting_at")
    return date.fromisoformat(raw[:10]) if raw else fallback


def _parse_timestamp(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        raise AuthFailed(
            f"Analytics API rejected the key ({response.status_code}); "
            "it must be an Analytics key with read:analytics on an Enterprise plan"
        )
    if response.status_code == 404:
        raise NotEntitled("Analytics API not available for this organisation")
    if response.status_code >= 400:
        raise ConnectorError(f"{response.status_code} from {response.request.url}")
