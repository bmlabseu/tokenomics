"""Redistribution of shared and idle cost.

Two things this gets right that are easy to get wrong:

Coefficients are computed over the **unfiltered** population. Redistributing
after a filter makes the surviving subjects absorb the whole company's shared
cost, so a team's number changes depending on what else is on screen. The
filtered-out portion is binned into `__filtered__` and dropped by the caller.

Coefficients are per token type, not one blended scalar. Cache reads and output
tokens differ by an order of magnitude in price, so a single coefficient
misallocates whenever two subjects have different token mixes.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from attribution.buckets import FILTERED, IDLE, SHARED, is_reserved


@dataclass(frozen=True)
class Direct:
    """One subject's directly attributed cost, split by token type."""

    key: str
    cost_micros: Mapping[str, int]

    @property
    def total(self) -> int:
        return sum(self.cost_micros.values())


@dataclass(frozen=True)
class Allocation:
    key: str
    direct_micros: int = 0
    shared_micros: int = 0
    idle_micros: int = 0

    @property
    def total_micros(self) -> int:
        return self.direct_micros + self.shared_micros + self.idle_micros


@dataclass(frozen=True)
class Result:
    allocations: list[Allocation]
    # Computed so the kept subjects' numbers do not move, then dropped.
    filtered: Allocation
    # A pool with no basis anywhere. Kept visible rather than silently spread.
    unallocable_micros: int = 0
    coefficients: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def total_micros(self) -> int:
        return (
            sum(a.total_micros for a in self.allocations)
            + self.filtered.total_micros
            + self.unallocable_micros
        )


def apportion(pool_micros: int, weights: Mapping[str, int]) -> dict[str, int]:
    """Split an integer pool by integer weights, exactly.

    Largest remainder, ties broken by key. Integer micros throughout: the parts
    must sum to the pool, and float shares plus a rounding pass do not.
    """
    total = sum(weights.values())
    if total <= 0 or pool_micros == 0:
        return dict.fromkeys(weights, 0)

    shares = {}
    remainders = []
    for key, weight in weights.items():
        scaled = pool_micros * weight
        shares[key] = scaled // total
        remainders.append((scaled % total, key))

    leftover = pool_micros - sum(shares.values())
    for _, key in sorted(remainders, key=lambda item: (-item[0], item[1]))[:leftover]:
        shares[key] += 1
    return shares


def _weights(rows: list[Direct], token_type: str) -> dict[str, int]:
    weights = {row.key: row.cost_micros.get(token_type, 0) for row in rows}
    if sum(weights.values()) > 0:
        return weights
    # A seat or subscription pool has no matching token type. Falling back to
    # total direct spend keeps it allocable instead of stranding it.
    return {row.key: row.total for row in rows}


def allocate(
    direct: Iterable[Direct],
    pools: Mapping[str, Mapping[str, int]] | None = None,
    keep: Iterable[str] | None = None,
) -> Result:
    """Distribute `pools` across `direct`, then apply `keep`.

    `pools` maps a reserved bucket (`__shared__`, `__idle__`) to per-token-type
    micros. `keep` is the filter: subjects outside it end up in `__filtered__`.
    """
    rows = list(direct)
    for row in rows:
        if is_reserved(row.key):
            raise ValueError(f"{row.key} is a reserved bucket and cannot be a subject")

    pools = pools or {}
    kept = None if keep is None else set(keep)

    shared: dict[str, int] = defaultdict(int)
    idle: dict[str, int] = defaultdict(int)
    coefficients: dict[str, dict[str, int]] = {}
    unallocable = 0

    for bucket, by_token_type in pools.items():
        sink = idle if bucket == IDLE else shared
        if bucket not in (SHARED, IDLE):
            raise ValueError(f"{bucket} is not a distributable pool")
        for token_type, amount in by_token_type.items():
            if amount == 0:
                continue
            weights = _weights(rows, token_type)
            if sum(weights.values()) <= 0:
                unallocable += amount
                continue
            coefficients.setdefault(bucket, {})
            for key, share in apportion(amount, weights).items():
                sink[key] += share
                coefficients[bucket][key] = coefficients[bucket].get(key, 0) + share

    allocations = []
    bin_direct = bin_shared = bin_idle = 0
    for row in rows:
        allocation = Allocation(
            key=row.key,
            direct_micros=row.total,
            shared_micros=shared[row.key],
            idle_micros=idle[row.key],
        )
        if kept is not None and row.key not in kept:
            bin_direct += allocation.direct_micros
            bin_shared += allocation.shared_micros
            bin_idle += allocation.idle_micros
            continue
        allocations.append(allocation)

    return Result(
        allocations=allocations,
        filtered=Allocation(FILTERED, bin_direct, bin_shared, bin_idle),
        unallocable_micros=unallocable,
        coefficients=coefficients,
    )
