"""DeepSeek, which does not have a usage API.

This connector exists to say that clearly, in code, once -- rather than have
every future reader re-derive it from the docs.

DeepSeek's public API is the OpenAI-compatible inference surface plus exactly
one account endpoint, `GET /user/balance`. There is no usage report, no cost
report, no per-API-key breakdown and no time-ranged query of any kind. Usage
history lives in the console at platform.deepseek.com/usage, exportable as CSV
by a human with a browser session; there is no documented API behind it.

So `probe()` works and is genuinely useful -- it proves a key is live and reads
the remaining balance -- and `fetch()` raises. That asymmetry is the honest
shape. A connector that returned an empty iterable would report every DeepSeek
month as zero spend, which is the exact failure this package is built to avoid:
"we cannot see this" quietly becoming "this is zero".

Two things the balance figure is not, and must never be turned into:

  * It is a wallet, not a bill. It falls when tokens are spent and rises on a
    top-up, so differencing it over time measures net cash movement, not usage,
    and a single top-up would read as negative spend.
  * `granted_balance` is promotional credit with an expiry DeepSeek does not
    report. It can drop to zero without anything being consumed.

Neither belongs in a UsageRecord, so neither is emitted as one.

If DeepSeek ships a usage endpoint, the work here is a `fetch()` body and a
capabilities set; everything else already fits.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

import httpx

from connectors import retry
from connectors.base import (
    Capability,
    CredentialError,
    ProbeResult,
    ProviderError,
    RateLimited,
    UsageProvider,
    UsageRecord,
    Window,
)
from connectors.ratelimit import acquire

BASE_URL = "https://api.deepseek.com"
BALANCE_URL = f"{BASE_URL}/user/balance"
TARGET_RPM = 60


class DeepSeekProvider(UsageProvider):
    key = "deepseek"
    display_name = "DeepSeek — account balance only"
    namespace = "deepseek"
    # Empty, and not by oversight. The vendor reports no usage at all, so there
    # is no dimension to declare. A UI that reads this correctly offers the
    # customer nothing to switch on, which is the truthful outcome.
    capabilities: frozenset[Capability] = frozenset()
    # max_window_days is inherited and meaningless here: there is no endpoint
    # that takes a time range, so nothing is ever chunked.

    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
        return cls(creds["api_key"], tenant_id=tenant_id)

    def __init__(self, api_key: str, *, tenant_id: int | None = None, timeout: float = 30.0):
        self.api_key = api_key
        self.tenant_id = tenant_id
        self.timeout = timeout

    # -- transport ---------------------------------------------------------

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}

    def _balance(self, http: httpx.Client) -> dict:
        if self.tenant_id is not None:
            acquire(
                f"deepseek:balance:{self.tenant_id}",
                rate_per_second=TARGET_RPM / 60,
                burst=10,
            )
        response = retry.get(http, BALANCE_URL, headers=self._headers)
        if response.status_code in (401, 403):
            raise CredentialError(
                "DeepSeek rejected the key. /user/balance takes the same API "
                "key as inference, as a bearer token."
            )
        if response.status_code == 429:
            raise RateLimited(int(response.headers.get("retry-after", 60)))
        response.raise_for_status()
        return response.json()

    # -- contract ----------------------------------------------------------

    def probe(self) -> ProbeResult:
        try:
            with httpx.Client(timeout=self.timeout) as http:
                body = self._balance(http)
        except CredentialError as exc:
            return ProbeResult(ok=False, hint=str(exc))
        except RateLimited:
            # Authenticated, just throttled. Telling an admin to rotate a
            # working key would be worse than saying nothing.
            return ProbeResult(ok=True, hint="Rate limited while probing; the key is valid.")
        except httpx.HTTPError as exc:
            return ProbeResult(ok=False, hint=f"Could not reach DeepSeek: {exc}")

        detail = balance_detail(body)
        hint = (
            "The key works. DeepSeek publishes no usage API, so this connector "
            "can report the remaining balance and nothing else; per-day usage "
            "exists only as a CSV export from the console."
        )
        if not body.get("is_available", True):
            hint = "The key works, but DeepSeek reports the balance as exhausted."
        return ProbeResult(ok=True, hint=hint, detail=detail)

    def fetch(self, window: Window) -> Iterable[UsageRecord]:
        # Raised eagerly rather than from inside a generator body: a generator
        # would not fail until something iterated it, and a caller that only
        # counts rows would record a clean zero-spend period.
        raise ProviderError(
            "DeepSeek exposes no usage or billing API. The only account "
            "endpoint is GET /user/balance, which reports remaining funds, not "
            "consumption -- differencing it would read a top-up as negative "
            f"spend. Nothing can be fetched for {window.start}..{window.end}. "
            "Per-day usage is available only as a CSV export from "
            "platform.deepseek.com/usage."
        )


# -- parsing ---------------------------------------------------------------


def balance_detail(body: dict) -> dict[str, str]:
    """Flatten /user/balance into ProbeResult.detail.

    DeepSeek returns one entry per currency (CNY and USD are both documented),
    so the currency is part of every key: two accounts' "total" are not
    comparable, and a bare number would invite summing them.
    """
    detail = {"is_available": str(bool(body.get("is_available"))).lower()}
    for info in body.get("balance_infos") or []:
        currency = (info.get("currency") or "").upper()
        if not currency:
            continue
        for field in ("total_balance", "granted_balance", "topped_up_balance"):
            micros = to_micros(info.get(field))
            if micros is not None:
                detail[f"{currency}.{field}_micros"] = str(micros)
    return detail


def to_micros(amount: object) -> int | None:
    """Decimal strings ("110.00") to integer micros.

    Via Decimal, not float: these are money (CLAUDE.md invariant 4), and the
    vendor hands them over as strings precisely so they do not have to survive a
    binary float on the way in.
    """
    if amount is None:
        return None
    try:
        return int((Decimal(str(amount)) * 1_000_000).to_integral_value())
    except (InvalidOperation, ValueError):
        return None
