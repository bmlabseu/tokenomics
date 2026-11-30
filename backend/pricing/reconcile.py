"""N-source price agreement.

A price becomes canonical only when at least two independent sources agree
within a tolerance. Anything short of that is skipped, never guessed: a wrong
price is worse than a missing one, because a missing one shows up as
`UnpricedModel` and a wrong one shows up as a plausible dashboard.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from django.db import transaction
from django.utils import timezone

from pricing.models import ModelPrice

logger = logging.getLogger(__name__)

# Sources round differently (per-token floats, per-million decimals, decimal
# strings), so exact equality would reject prices that are the same number.
TOLERANCE = 0.01
MIN_SOURCES = 2


class Skip:
    NO_SOURCES = "no_sources"
    SINGLE_SOURCE = "single_source"
    NO_AGREEMENT = "no_agreement"
    AGREED = "agreed"


@dataclass(frozen=True)
class SourcePrice:
    source: str
    micros_per_million: int
    url: str = ""


@dataclass(frozen=True)
class Outcome:
    """The result of reconciling one (provider, model, token_type)."""

    reason: str
    micros_per_million: int | None
    agreed: tuple[str, ...]
    quoted: dict[str, int]

    @property
    def accepted(self) -> bool:
        return self.micros_per_million is not None

    def audit(self) -> dict:
        return audit(self.quoted, self.agreed, self.micros_per_million)


def audit(quoted: dict[str, int], agreed: tuple[str, ...] | list[str], chosen: int | None) -> dict:
    """The `SourcePrices` record persisted on the row."""
    return {
        "chosen": chosen,
        "agreed": list(agreed),
        "quoted": dict(quoted),
        "tolerance": TOLERANCE,
        "reconciled_at": timezone.now().isoformat(),
    }


def reconcile(
    prices: list[SourcePrice],
    *,
    tolerance: float = TOLERANCE,
    min_sources: int = MIN_SOURCES,
) -> Outcome:
    # A source quoting zero is reporting an absent price, not a free model.
    # Letting two of those agree would put a zero on a dashboard.
    usable = {p.source: p.micros_per_million for p in prices if p.micros_per_million > 0}
    quoted = {p.source: p.micros_per_million for p in prices}

    if not usable:
        return Outcome(Skip.NO_SOURCES, None, (), quoted)
    if len(usable) < min_sources:
        return Outcome(Skip.SINGLE_SOURCE, None, (), quoted)

    cluster = _largest_agreeing(usable, tolerance)
    if len(cluster) < min_sources:
        return Outcome(Skip.NO_AGREEMENT, None, (), quoted)

    # The lower median, so the canonical figure is always a value some source
    # actually quoted rather than an average nobody published.
    chosen = cluster[(len(cluster) - 1) // 2][1]
    return Outcome(Skip.AGREED, chosen, tuple(sorted(name for name, _ in cluster)), quoted)


def _largest_agreeing(usable: dict[str, int], tolerance: float) -> list[tuple[str, int]]:
    """Widest window of sorted quotes spanning no more than `tolerance`.

    Ties go to the cheapest window, which keeps the result deterministic and
    errs low rather than high.
    """
    ordered = sorted(usable.items(), key=lambda item: (item[1], item[0]))
    best: list[tuple[str, int]] = []
    for i, (_, low) in enumerate(ordered):
        j = i
        while j + 1 < len(ordered) and ordered[j + 1][1] - low <= tolerance * low:
            j += 1
        if j - i + 1 > len(best):
            best = ordered[i : j + 1]
    return best


def record(
    *,
    provider: str,
    model: str,
    token_type: str,
    outcome: Outcome,
    on_date: date,
    namespace: str | None = None,
    source: str = "",
    variant: str = "",
) -> str:
    """Version one reconciled price into the dated table.

    A changed price closes the open row and opens a new one from `on_date`;
    editing in place would silently restate every closed month.

    `variant` must be part of every filter and every lookup here, not just a
    default on the created row: "fast" is its own rate table (see
    `ModelPrice.variant`'s docstring), and without this the standard-rate
    reconciliation for a model that also has an open "fast" row would match
    that fast row as `current` (an unfiltered `.filter(...).first()` has no
    ordering that prefers one variant over another when both share
    `valid_from`), silently overwrite its price with the standard rate, and
    leave `variant="fast"` sitting on a row that no longer charges the fast
    rate -- exactly the kind of wrong-not-missing price this module's module
    docstring says is worse than an unpriced model.
    """
    if not outcome.accepted:
        raise ValueError(f"{model}/{token_type} did not reach agreement")

    rows = ModelPrice.objects.filter(
        provider=provider,
        namespace=namespace,
        model=model,
        token_type=token_type,
        variant=variant,
    )
    with transaction.atomic():
        current = rows.filter(valid_to__isnull=True).order_by("-valid_from").first()

        if current and current.usd_micros_per_million_tokens == outcome.micros_per_million:
            current.source_prices = outcome.audit()
            if source:
                current.source = source
            current.save(update_fields=["source_prices", "source"])
            return "unchanged"

        if current and current.valid_from >= on_date:
            # Same day as the open row: replace it rather than open a zero-width
            # interval the valid_range constraint would reject anyway.
            current.usd_micros_per_million_tokens = outcome.micros_per_million
            current.source_prices = outcome.audit()
            current.source = source or current.source
            current.save(update_fields=["usd_micros_per_million_tokens", "source_prices", "source"])
            return "created"

        if current:
            current.valid_to = on_date
            current.save(update_fields=["valid_to"])

        ModelPrice.objects.update_or_create(
            provider=provider,
            namespace=namespace,
            model=model,
            token_type=token_type,
            variant=variant,
            valid_from=on_date,
            defaults={
                "usd_micros_per_million_tokens": outcome.micros_per_million,
                "valid_to": None,
                "source": source,
                "source_prices": outcome.audit(),
            },
        )
        return "superseded" if current else "created"


__all__ = [
    "MIN_SOURCES",
    "TOLERANCE",
    "Outcome",
    "Skip",
    "SourcePrice",
    "audit",
    "reconcile",
    "record",
]
