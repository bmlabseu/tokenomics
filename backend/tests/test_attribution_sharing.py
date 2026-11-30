"""Shared and idle redistribution, the `__filtered__` bin, and integer micros."""

from __future__ import annotations

import pytest

from attribution.buckets import FILTERED, IDLE, SHARED
from attribution.sharing import Direct, allocate, apportion

# Same total direct spend, opposite token mixes. A single blended coefficient
# cannot tell these two apart; per-token-type coefficients can.
TEAM_A = Direct("team-a", {"input": 900_000, "output": 100_000})
TEAM_B = Direct("team-b", {"input": 100_000, "output": 900_000})

POOL = {SHARED: {"input": 100_000, "output": 1_000_000}}


def _by_key(result):
    return {allocation.key: allocation for allocation in result.allocations}


def test_share_is_identical_whether_or_not_a_filter_is_applied():
    """The bug this exists to prevent.

    Redistribute after filtering and the surviving team absorbs the whole
    company's shared cost, so its number moves depending on what else is on
    screen.
    """
    unfiltered = _by_key(allocate([TEAM_A, TEAM_B], POOL))
    filtered = _by_key(allocate([TEAM_A, TEAM_B], POOL, keep={"team-a"}))

    assert filtered.keys() == {"team-a"}
    assert filtered["team-a"] == unfiltered["team-a"]


def test_the_filtered_out_portion_is_binned_not_redistributed():
    result = allocate([TEAM_A, TEAM_B], POOL, keep={"team-a"})
    unfiltered = _by_key(allocate([TEAM_A, TEAM_B], POOL))

    assert result.filtered.key == FILTERED
    assert result.filtered.shared_micros == unfiltered["team-b"].shared_micros
    assert result.filtered.direct_micros == TEAM_B.total
    # The bin exists so the totals still reconcile before it is dropped.
    assert result.total_micros == unfiltered["team-a"].total_micros + TEAM_B.total + (
        unfiltered["team-b"].shared_micros
    )


def test_coefficients_are_per_token_type_not_one_blended_scalar():
    result = _by_key(allocate([TEAM_A, TEAM_B], POOL))

    # input: 100_000 * 0.9, output: 1_000_000 * 0.1
    assert result["team-a"].shared_micros == 90_000 + 100_000
    assert result["team-b"].shared_micros == 10_000 + 900_000

    blended = (100_000 + 1_000_000) // 2
    assert result["team-a"].shared_micros != blended


def test_the_parts_sum_to_the_pool_exactly():
    rows = [Direct(f"t{i}", {"input": 1}) for i in range(3)]
    result = allocate(rows, {SHARED: {"input": 100}})

    assert sum(a.shared_micros for a in result.allocations) == 100
    # Largest remainder, ties broken by key: no float, no rounding drift.
    assert sorted(a.shared_micros for a in result.allocations) == [33, 33, 34]


def test_idle_falls_back_to_total_spend_when_it_has_no_token_type():
    result = _by_key(allocate([TEAM_A, TEAM_B], {IDLE: {"seat": 1_000_000}}))

    assert result["team-a"].idle_micros == 500_000
    assert result["team-b"].idle_micros == 500_000
    assert result["team-a"].shared_micros == 0


def test_a_pool_with_no_basis_anywhere_stays_visible():
    result = allocate([], {SHARED: {"input": 1_000}})

    assert result.unallocable_micros == 1_000
    assert result.total_micros == 1_000


def test_a_reserved_key_cannot_be_a_subject():
    with pytest.raises(ValueError, match="reserved"):
        allocate([Direct(SHARED, {"input": 1})], {})


def test_an_unknown_pool_is_refused():
    with pytest.raises(ValueError, match="not a distributable pool"):
        allocate([TEAM_A], {"__filtered__": {"input": 1}})


@pytest.mark.parametrize(
    ("pool", "weights"),
    [
        (0, {"a": 1, "b": 1}),
        (7, {"a": 0, "b": 0}),
        (1, {"a": 1, "b": 1, "c": 1}),
        (999_999_999, {"a": 7, "b": 11, "c": 13}),
    ],
)
def test_apportion_never_creates_or_loses_micros(pool, weights):
    shares = apportion(pool, weights)
    expected = pool if sum(weights.values()) > 0 else 0
    assert sum(shares.values()) == expected
    assert all(share >= 0 for share in shares.values())


def test_no_filter_keeps_everything():
    result = allocate([TEAM_A, TEAM_B], POOL)
    assert result.filtered.total_micros == 0
    assert len(result.allocations) == 2
