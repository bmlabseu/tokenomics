"""Audit: does the `__filtered__` bin actually stop filter inflation?

The claim under test is that a team's number must not move because of what else
is on screen. These are written so they fail if the bin is missing or if the
coefficients are computed after the filter instead of before it.
"""

from __future__ import annotations

import pytest

from attribution.buckets import FILTERED, IDLE, SHARED
from attribution.sharing import Direct, allocate

# Three teams, deliberately with different token mixes: a single blended
# coefficient would misallocate here and the numbers would not line up.
TEAM_A = Direct("team-a", {"input": 300_000, "output": 100_000, "cache_read": 900_000})
TEAM_B = Direct("team-b", {"input": 700_000, "output": 500_000, "cache_read": 100_000})
TEAM_C = Direct("team-c", {"input": 1_000, "output": 400_000, "cache_read": 3_000})

ALL = [TEAM_A, TEAM_B, TEAM_C]
POOLS = {
    SHARED: {"input": 1_234_567, "output": 89_101, "cache_read": 55_555},
    IDLE: {"seat": 7_000_003},
}


def _by_key(result):
    return {allocation.key: allocation for allocation in result.allocations}


def test_a_teams_number_is_identical_filtered_and_unfiltered():
    """The whole point. Fails if redistribution happens after the filter."""
    unfiltered = _by_key(allocate(ALL, POOLS))["team-a"]
    filtered = _by_key(allocate(ALL, POOLS, keep={"team-a"}))["team-a"]

    assert filtered == unfiltered
    assert filtered.shared_micros == unfiltered.shared_micros
    assert filtered.idle_micros == unfiltered.idle_micros
    assert filtered.total_micros == unfiltered.total_micros


@pytest.mark.parametrize("keep", [{"team-a"}, {"team-a", "team-b"}, {"team-b", "team-c"}, set()])
def test_no_subset_on_screen_changes_any_surviving_teams_number(keep):
    baseline = _by_key(allocate(ALL, POOLS))
    result = _by_key(allocate(ALL, POOLS, keep=keep))

    assert set(result) == keep
    for key, allocation in result.items():
        assert allocation == baseline[key]


def test_the_excluded_share_is_binned_not_dropped_and_the_total_is_conserved():
    full = allocate(ALL, POOLS)
    filtered = allocate(ALL, POOLS, keep={"team-a"})

    assert filtered.filtered.key == FILTERED
    assert filtered.total_micros == full.total_micros
    # The bin holds exactly what team B and team C would have had.
    excluded = [_by_key(full)[key] for key in ("team-b", "team-c")]
    assert filtered.filtered.direct_micros == sum(a.direct_micros for a in excluded)
    assert filtered.filtered.shared_micros == sum(a.shared_micros for a in excluded)
    assert filtered.filtered.idle_micros == sum(a.idle_micros for a in excluded)


def test_the_bin_is_what_prevents_inflation():
    """The wrong way, for contrast: filter the population, then redistribute.

    If this did *not* inflate, the `__filtered__` machinery would be pointless
    and this test would be telling us so.
    """
    correct = _by_key(allocate(ALL, POOLS, keep={"team-a"}))["team-a"]
    naive = _by_key(allocate([TEAM_A], POOLS))["team-a"]

    assert naive.direct_micros == correct.direct_micros
    # Team A alone absorbs the whole company's shared and idle pools.
    assert naive.shared_micros > correct.shared_micros
    assert naive.idle_micros > correct.idle_micros


def test_pools_are_conserved_exactly_across_the_three_teams():
    result = allocate(ALL, POOLS)
    shared_total = sum(a.shared_micros for a in result.allocations)
    idle_total = sum(a.idle_micros for a in result.allocations)

    assert shared_total == sum(POOLS[SHARED].values())
    assert idle_total == sum(POOLS[IDLE].values())
    assert result.unallocable_micros == 0


def test_coefficients_are_per_token_type_not_one_blended_scalar():
    """Team C is output-heavy; a blended coefficient would under-serve it."""
    result = allocate(ALL, {SHARED: {"output": 1_000_000}})
    shares = {a.key: a.shared_micros for a in result.allocations}

    output_weights = {row.key: row.cost_micros["output"] for row in ALL}
    biggest_by_output = max(output_weights, key=output_weights.get)
    assert max(shares, key=shares.get) == biggest_by_output
    # Team A outspends team C overall but not on output, so a blended
    # coefficient would have given A the larger share.
    assert TEAM_A.total > TEAM_C.total
    assert shares["team-c"] > shares["team-a"]


def test_a_filter_that_keeps_nobody_still_conserves_the_pools():
    result = allocate(ALL, POOLS, keep=set())
    assert result.allocations == []
    assert result.filtered.total_micros == result.total_micros
