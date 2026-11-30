"""Mistral's Admin API, as a UsageProvider.

Mistral reports coding-agent usage through `GET /v1/admin/analytics/vibe/code/
usage/by_workspace`, which returns per-day, per-model token counts for a
workspace. That is the only Mistral surface that reports tokens broken down in a
way a cost engine can use, so it is the one this connector reads.

What it deliberately does not give us, and why the capabilities below are so
thin:

  * **No subject.** The response is a workspace aggregate. `active_users` is a
    headcount, not a list, and the only per-person endpoints Mistral exposes are
    under `analytics/vibe/work` (the assistant product), where the stats are
    message counts with no tokens attached. So a Vibe Code row cannot be
    attributed to a developer by this API at all, and every record here is
    `__unallocated__` (CLAUDE.md invariant 11 -- a row, never a null).
  * **No cost.** `/v1/admin/usage` does return money, but only per calendar
    month for the whole organisation, and its per-model leaf objects are typed
    `additionalProperties: true` in Mistral's own OpenAPI document -- the field
    names are simply not specified anywhere public. Parsing it would mean
    guessing at key names, so we do not read it. Cost is derived from our price
    table regardless (invariant 5); the only thing lost is a reconciliation
    input.
  * **No billing mode.** Vibe Code appears in Mistral's billing metrics as
    `vibe_tokens`, but nothing in the response says whether a given org is
    metered or on seats, so every row is BillingMode.UNKNOWN rather than a
    guess that would either double-count an invoice or hide a seat.

Two operational facts worth knowing before trusting a 404 from here. The Admin
API is Enterprise-only and marked Preview, so "not entitled" and "endpoint
moved" look identical. And Mistral's prose documentation still lists this route
as `analytics/vibe/usage/by_workspace`, without the `code` segment, while the
generated OpenAPI document uses the path below; the prose page also still refers
to the sibling product as `lechat`, a name absent from the spec entirely, which
is why the spec is treated as the newer of the two.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, time, timedelta

import httpx

from connectors import retry
from connectors.base import (
    BillingMode,
    Capability,
    CredentialError,
    ProbeResult,
    ProviderError,
    RateLimited,
    SubjectKind,
    SubjectRef,
    TokenCounts,
    UsageProvider,
    UsageRecord,
    Window,
)
from connectors.ratelimit import acquire

BASE_URL = "https://api.mistral.ai/v1/admin"
VIBE_CODE_BY_WORKSPACE = f"{BASE_URL}/analytics/vibe/code/usage/by_workspace"
TARGET_RPM = 60


class MistralProvider(UsageProvider):
    key = "mistral"
    display_name = "Mistral — Vibe Code usage"
    namespace = "mistral"
    capabilities = frozenset(
        {
            Capability.PER_MODEL,
            # Everything else is withheld on purpose; see the module docstring.
            # The same response does carry tool-call outcomes, but as a daily
            # organisation-wide tally with no model and no actor on it. There is
            # no usage row to hang it off, so declaring TOOL_OUTCOMES would
            # promise the UI a breakdown that fetch() cannot produce.
        }
    )
    # Not a documented vendor cap: the endpoint takes arbitrary Unix bounds and
    # states no limit. It answers with one unpaginated array per day per model,
    # so a year-long backfill would be a single enormous response. Chunking
    # bounds that, and costs only one extra request per month of history.
    max_window_days = 31

    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
        return cls(
            creds["admin_key"],
            workspace_id=config.get("workspace_id"),
            tenant_id=tenant_id,
        )

    def __init__(
        self,
        admin_key: str,
        *,
        workspace_id: str | None = None,
        tenant_id: int | None = None,
        timeout: float = 30.0,
    ):
        self.admin_key = admin_key
        # Omitted means every workspace in the organisation, summed. Kept as a
        # dimension either way so a per-workspace pull stays distinguishable
        # from an org-wide one after the fact.
        self.workspace_id = workspace_id
        self.tenant_id = tenant_id
        self.timeout = timeout

    # -- transport ---------------------------------------------------------

    @property
    def _headers(self) -> dict[str, str]:
        # The Admin API takes its own key in x-api-key. A workspace inference
        # key sent here authenticates as nothing and comes back 401.
        return {"x-api-key": self.admin_key}

    def _usage(self, http: httpx.Client, chunk: Window) -> dict:
        if self.tenant_id is not None:
            acquire(
                f"mistral:vibe_code:{self.tenant_id}",
                rate_per_second=TARGET_RPM / 60,
                burst=10,
            )
        params: dict[str, object] = {
            "start_time": _unix(chunk.start),
            # Mistral's own examples span a month as midnight-to-midnight, so
            # the upper bound is the start of the day after the last one wanted.
            "end_time": _unix(chunk.end + timedelta(days=1)),
        }
        if self.workspace_id:
            params["workspace_id"] = self.workspace_id

        response = retry.get(http, VIBE_CODE_BY_WORKSPACE, params=params, headers=self._headers)
        if response.status_code in (401, 403):
            raise CredentialError(
                "Mistral rejected the key. The Admin API needs an Admin API key "
                "from the Backoffice; a standard workspace API key never grants "
                "admin access."
            )
        if response.status_code == 404:
            raise ProviderError(
                "Mistral has no Vibe Code analytics at this path. The Admin API "
                "is Enterprise-only and in preview, so this is either a plan "
                "that does not include it or a route that has moved."
            )
        if response.status_code == 429:
            raise RateLimited(int(response.headers.get("retry-after", 60)))
        response.raise_for_status()
        return response.json()

    # -- contract ----------------------------------------------------------

    def probe(self) -> ProbeResult:
        yesterday = date.today() - timedelta(days=1)
        try:
            with httpx.Client(timeout=self.timeout) as http:
                body = self._usage(http, Window(yesterday, yesterday))
        except CredentialError as exc:
            return ProbeResult(ok=False, hint=str(exc))
        except RateLimited:
            # Rate limited means the key authenticated. Reporting failure would
            # send an admin off to rotate a credential that works.
            return ProbeResult(ok=True, hint="Rate limited while probing; the key is valid.")
        except ProviderError as exc:
            return ProbeResult(ok=False, hint=str(exc))
        except httpx.HTTPError as exc:
            return ProbeResult(ok=False, hint=f"Could not reach the Mistral Admin API: {exc}")

        rows = body.get("consumed_tokens") or []
        if not rows:
            return ProbeResult(
                ok=True,
                hint="The key works, but nobody used Vibe Code yesterday.",
                detail={"rows": "0"},
            )
        return ProbeResult(ok=True, detail={"rows": str(len(rows)), "day": yesterday.isoformat()})

    def fetch(self, window: Window) -> Iterable[UsageRecord]:
        with httpx.Client(timeout=self.timeout) as http:
            for chunk in self.windows(window):
                yield from _records(self._usage(http, chunk), chunk, self.workspace_id)


# -- parsing ---------------------------------------------------------------


def _unix(day: date) -> int:
    """Midnight UTC. Vendors bucket in UTC, and a local midnight shifts a day."""
    return int(datetime.combine(day, time.min, tzinfo=UTC).timestamp())


def _subject() -> SubjectRef:
    """Every Vibe Code row, because the endpoint reports a workspace total.

    MACHINE rather than PERSON is the load-bearing part: the kind decides
    whether a row is personal data with a retention clock. A workspace
    aggregate is not one person's data, and filing it as PERSON would invent a
    developer and give a team a per-head figure with a fictional head in it.
    """
    return SubjectRef(
        kind=SubjectKind.AGGREGATE,
        external_id="__unallocated__",
        namespace="mistral",
        display_name="Mistral Vibe Code (workspace total)",
    )


def _records(body: dict, chunk: Window, workspace_id: str | None) -> Iterator[UsageRecord]:
    subject = _subject()
    dimensions = {"product": "vibe_code", "workspace_id": workspace_id or "__all__"}

    for stat in body.get("consumed_tokens") or []:
        day = _parse_day(stat.get("day"))
        # The upper bound we send is the following midnight, and whether Mistral
        # treats it as inclusive is not documented. Dropping anything outside
        # the chunk keeps a boundary day from being counted by two chunks.
        if day is None or not (chunk.start <= day <= chunk.end):
            continue
        yield UsageRecord(
            day=day,
            subject=subject,
            model=stat.get("model") or "",
            tokens=TokenCounts(
                input=int(stat.get("input_tokens") or 0),
                output=int(stat.get("output_tokens") or 0),
                # Mistral reports one cache number. Splitting it across read and
                # creation would be an invention, and the two are priced
                # differently, so it all lands on the read side.
                cache_read=int(stat.get("cached_tokens") or 0),
            ),
            # Nothing in the response says metered or seat-covered.
            billing_mode=BillingMode.UNKNOWN,
            # No vendor cost: see the module docstring on /v1/admin/usage.
            cost_vendor_micros=None,
            dimensions=dimensions,
        )


def _parse_day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None
