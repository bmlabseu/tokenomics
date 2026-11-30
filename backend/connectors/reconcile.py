"""Reconciliation of generic provider facts: vendor vs derived.

The two figures mean different things and never agree by construction. The
vendor number is what the publisher claims (`cost_usd_vendor_micros`, a
reconciliation input); ours is derived from our own dated price table
(`cost_usd_derived_micros`, the displayed figure -- CLAUDE.md invariant 5). The
gap between them is the drift a finance view cares about: a systematic offset is
a pricing-table error, a one-provider offset is usually the vendor reporting
something our table does not model.

`reconciliation_by_provider` exists so that drift is visible in a number,
grouped by provider, before any UI is built on top of it (Phase 5).
"""

from __future__ import annotations

from datetime import date

from django.db.models import Count, Sum

from connectors.generic import ProviderDay


def reconciliation_by_provider(tenant_id: int, start: date, end: date) -> dict[str, dict]:
    """Sum vendor and derived micros per provider over [start, end] (inclusive).

    Returns ``{provider: {vendor_micros, derived_micros, delta_micros, rows,
    provisional}}``. Rows with a missing vendor or derived sum contribute None
    for that side, so a provider whose vendor never reports dollars does not
    invent a zero to reconcile against. ``provisional`` is True when any row in
    the range is still inside `FINALITY_DAYS`: enterprise figures are revised
    after the fact, so a young number is provisional regardless of what it says.
    """
    qs = ProviderDay.objects.filter(tenant_id=tenant_id, day__gte=start, day__lte=end)

    grouped = (
        qs.values("provider")
        .annotate(
            vendor=Sum("cost_usd_vendor_micros"),
            derived=Sum("cost_usd_derived_micros"),
            rows=Count("id"),
        )
        .order_by("provider")
    )

    result: dict[str, dict] = {}
    for row in grouped:
        provider = row["provider"] or "unknown"
        vendor = row["vendor"]
        derived = row["derived"]
        delta = None if derived is None or vendor is None else derived - vendor
        result[provider] = {
            "vendor_micros": vendor,
            "derived_micros": derived,
            "delta_micros": delta,
            "rows": row["rows"],
            "provisional": any(d.is_provisional for d in qs.filter(provider=provider)),
        }
    return result
