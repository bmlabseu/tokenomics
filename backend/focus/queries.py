"""The FOCUS projection, and the one guarded way to run it.

Every read goes through `analytics.guard.TenantQuery`, which refuses SQL that
does not bind `{tenant_id:String}`. The export needs bytes rather than dicts, so
it extends that class instead of reaching past it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from analytics.guard import TenantQuery
from focus import columns

VIEW = "v_focus_cost_and_usage"

MAX_RANGE_DAYS = 400
PAGE_SIZE = 1000
MAX_PAGE_SIZE = 10_000
# Kept under the guard's max_result_rows so a large export pages rather than
# failing at the server's limit.
EXPORT_CHUNK_ROWS = 100_000

# Tokens-as-virtual-currency, the reading FOCUS 1.2 added these columns for.
# Off by default: Anthropic prices per token in USD rather than selling a
# prepaid token allocation, so USD is the honest PricingCurrency. 1.4 also
# tightened CurrencyFormat to ISO 4217 while keeping virtual-currency examples,
# which is unresolved in the ratified text -- another reason not to default to it.
_VIRTUAL_CURRENCY = {
    "PricingCurrency": "'Tokens'",
    "PricingCurrencyEffectiveCost": "`PricingQuantity`",
    "PricingCurrencyListUnitPrice": "toDecimal64(1, 0)",
    "PricingCurrencyContractedUnitPrice": "toDecimal64(1, 0)",
}


@dataclass(frozen=True)
class Window:
    tenant_id: str
    start: date
    end: date
    virtual_currency: bool = False


def projection(virtual_currency: bool = False) -> str:
    parts = []
    for column in columns.COLUMNS:
        if column.name in columns.DATETIME_COLUMNS:
            # Formatted here rather than in each renderer, so JSON, CSV and
            # Parquet cannot disagree about the timestamp format.
            expression = f"formatDateTime(`{column.name}`, '{columns.DATETIME_FORMAT}')"
        elif virtual_currency and column.name in _VIRTUAL_CURRENCY:
            expression = _VIRTUAL_CURRENCY[column.name]
        else:
            expression = f"`{column.name}`"
        parts.append(f"{expression} AS `{column.name}`")
    return ",\n    ".join(parts)


# ClickHouse output formats we will interpolate. Callers validate too, but the
# check belongs here: this is the only place a caller-supplied string reaches SQL.
ALLOWED_FORMATS = frozenset({"CSV", "CSVWithNames", "Parquet", "JSONEachRow"})


def sql(window: Window, *, fmt: str | None = None) -> str:
    if fmt is not None and fmt not in ALLOWED_FORMATS:
        raise ValueError(f"Refusing to interpolate unknown ClickHouse format {fmt!r}")

    clause = f"\nFORMAT {fmt}" if fmt else ""
    # Interpolates only constants and the allowlisted format; tenant, dates and
    # paging are bound parameters. See the S608 note in pyproject.toml.
    return f"""
SELECT
    {projection(window.virtual_currency)}
FROM {VIEW}(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND charge_day >= {{start:Date}}
  AND charge_day <= {{end:Date}}
ORDER BY `ChargePeriodStart`, `SkuId`, `ResourceId`
LIMIT {{limit:UInt32}} OFFSET {{offset:UInt32}}{clause}
"""


COUNT_SQL = f"""
SELECT count() AS rows
FROM {VIEW}(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND charge_day >= {{start:Date}}
  AND charge_day <= {{end:Date}}
"""


class FocusQuery(TenantQuery):
    """Adds a bytes-returning path for the export renderers.

    ClickHouse writes CSV and Parquet itself, which is why this exists: it keeps
    a Parquet encoder out of the dependency list and the formatting decision in
    one place.
    """

    def count(self, window: Window) -> int:
        rows = self.run(COUNT_SQL, {"start": window.start, "end": window.end})
        return int(rows[0]["rows"]) if rows else 0

    def page(self, window: Window, *, limit: int, offset: int) -> list[dict]:
        return self.run(
            sql(window),
            {"start": window.start, "end": window.end, "limit": limit, "offset": offset},
        )

    def raw(self, window: Window, *, fmt: str, limit: int, offset: int) -> bytes:
        # The guard's client is the only read-only, limit-pinned connection we
        # have; reaching for a fresh one here would bypass those settings.
        from analytics import guard

        statement = sql(window, fmt=fmt)
        self._assert_scoped(statement)
        parameters = {
            "tenant_id": self.tenant_id,
            "start": window.start,
            "end": window.end,
            "limit": limit,
            "offset": offset,
        }
        with self._slot():
            return guard._clickhouse().raw_query(statement, parameters=parameters)


__all__ = [
    "COUNT_SQL",
    "EXPORT_CHUNK_ROWS",
    "MAX_PAGE_SIZE",
    "MAX_RANGE_DAYS",
    "PAGE_SIZE",
    "VIEW",
    "FocusQuery",
    "Window",
    "projection",
    "sql",
]
