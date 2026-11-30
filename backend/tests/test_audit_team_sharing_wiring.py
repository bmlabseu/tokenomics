"""team_summary must actually reach attribution.sharing.

The allocation maths was correct and unreachable: nothing called `allocate`, so
team numbers carried no redistribution and the `__filtered__` bin protected
nothing in production.
"""

from __future__ import annotations

import pytest

from analytics import queries
from analytics.queries import Scope, Window
from attribution.buckets import UNASSIGNED
from tenants.models import DataPolicy

pytestmark = pytest.mark.django_db


ROWS = [
    {
        "team_id": "platform",
        "developers": 9,
        "sessions": 40,
        "requests": 400,
        "cost_usd_micros": 600_000,
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    },
    {
        "team_id": "core",
        "developers": 7,
        "sessions": 20,
        "requests": 200,
        "cost_usd_micros": 300_000,
        "input_tokens": 8,
        "output_tokens": 4,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    },
    {
        "team_id": "data",
        "developers": 6,
        "sessions": 10,
        "requests": 100,
        "cost_usd_micros": 100_000,
        "input_tokens": 4,
        "output_tokens": 2,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    },
    {
        "team_id": "",
        "developers": 5,
        "sessions": 5,
        "requests": 50,
        "cost_usd_micros": 200_000,
        "input_tokens": 2,
        "output_tokens": 1,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    },
]


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(queries.TenantQuery, "run", lambda self, sql, params=None: list(ROWS))


@pytest.fixture
def scope():
    return Scope(policy=DataPolicy(min_group_size=5), role="owner")


@pytest.fixture
def window():
    from datetime import date

    return Window(tenant_id="1", start=date(2026, 8, 1), end=date(2026, 8, 31))


def _by_team(rows):
    return {row["team_id"]: row for row in rows}


def test_default_leaves_the_pool_visible(stub, window, scope):
    """No redistribution unless asked: the unassigned bucket is a row, not a null."""
    rows = _by_team(queries.team_summary(window, scope))

    assert UNASSIGNED in rows
    assert rows["platform"]["cost"]["value"] == 600_000


def test_sharing_distributes_the_unassigned_pool(stub, window, scope):
    rows = _by_team(queries.team_summary(window, scope, share="proportional"))

    # 200_000 spread over 600/300/100 -> 120/60/20.
    assert rows["platform"]["shared_cost"]["value"] == 120_000
    assert rows["platform"]["cost"]["value"] == 720_000
    assert UNASSIGNED not in rows, "A spread pool must not also remain as its own row"


def test_a_spread_figure_never_collapses_into_the_direct_one(stub, window, scope):
    """The measured number has to stay recoverable beside the modelled one."""
    row = _by_team(queries.team_summary(window, scope, share="proportional"))["platform"]

    assert row["direct_cost"]["value"] == 600_000
    assert row["shared_cost"]["value"] == 120_000
    assert row["shared_method"] == "proportional"


def test_conservation(stub, window, scope):
    rows = queries.team_summary(window, scope, share="proportional")
    total = sum(row["cost"]["value"] for row in rows)

    assert total == sum(r["cost_usd_micros"] for r in ROWS)


ZERO_DIRECT_ROWS = [{**row, "cost_usd_micros": 0} if row["team_id"] else row for row in ROWS]


def test_a_pool_nobody_can_absorb_is_still_a_row(monkeypatch, window, scope):
    """Invariant 11: the pool is a row, never a silent shortfall.

    With no direct spend anywhere the engine cannot compute a coefficient and
    reports the whole pool as unallocable. That amount must still be on the
    page, or the team list sums to less than the invoice.
    """
    monkeypatch.setattr(queries.TenantQuery, "run", lambda self, sql, params: ZERO_DIRECT_ROWS)

    rows = queries.team_summary(window, scope, share="proportional")

    total = sum(row["cost"]["value"] for row in rows)
    assert total == sum(r["cost_usd_micros"] for r in ZERO_DIRECT_ROWS)
    assert UNASSIGNED in {row["team_id"] for row in rows}


def test_keep_applies_to_the_unassigned_row_too(stub, window, scope):
    """A filtered view must not carry the org-wide pool past the filter."""
    rows = queries.team_summary(window, scope, keep=["platform"])

    assert {row["team_id"] for row in rows} == {"platform"}

    rows = queries.team_summary(window, scope, keep=["platform", UNASSIGNED])

    assert {row["team_id"] for row in rows} == {"platform", UNASSIGNED}


def test_a_filter_does_not_inflate_the_kept_team(stub, window, scope):
    """The defect the __filtered__ bin exists to prevent.

    Redistribute after filtering and `platform` absorbs the whole pool; its
    number would then depend on what else happened to be on screen.
    """
    unfiltered = _by_team(queries.team_summary(window, scope, share="proportional"))
    filtered = _by_team(
        queries.team_summary(window, scope, share="proportional", keep=["platform"])
    )

    assert filtered.keys() == {"platform"}
    assert filtered["platform"]["cost"] == unfiltered["platform"]["cost"]
    assert filtered["platform"]["shared_cost"]["value"] == 120_000, (
        "platform absorbed more than its share once a filter was applied"
    )


# Two teams with the *same* direct spend but opposite token mixes: one
# entirely input tokens, one entirely output. A single blended weight (the
# DEBT-01 shape this replaces) would split the pool 50/50 between them,
# since their direct costs tie. Per-type coefficients must not: the pool
# below is 80% input-priced, 20% output-priced, so the input specialist
# should absorb most of it and the output specialist should absorb little.
MIXED_ROWS = [
    {
        "team_id": "input-heavy",
        "developers": 5,
        "sessions": 10,
        "requests": 100,
        "cost_usd_micros": 600_000,
        "input_tokens": 100,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    },
    {
        "team_id": "output-heavy",
        "developers": 5,
        "sessions": 10,
        "requests": 100,
        "cost_usd_micros": 600_000,
        "input_tokens": 0,
        "output_tokens": 100,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    },
    {
        "team_id": "",
        "developers": 5,
        "sessions": 5,
        "requests": 50,
        "cost_usd_micros": 200_000,
        "input_tokens": 80,
        "output_tokens": 20,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    },
]


def test_two_teams_with_different_token_mixes_get_different_coefficients(
    monkeypatch, window, scope
):
    """The correctness claim DEBT-01 tracked: per-token-type weighting, not
    one blended scalar standing in for all four types."""
    monkeypatch.setattr(queries.TenantQuery, "run", lambda self, sql, params=None: list(MIXED_ROWS))

    rows = _by_team(queries.team_summary(window, scope, share="proportional"))

    # The pool's 200,000 splits 160,000 input / 40,000 output (80/20 of its
    # own tokens). The input specialist is the only bidder for the input
    # bucket and the output specialist the only bidder for the output one,
    # so each absorbs its whole bucket and nothing of the other's.
    assert rows["input-heavy"]["shared_cost"]["value"] == 160_000
    assert rows["output-heavy"]["shared_cost"]["value"] == 40_000
    assert (
        rows["input-heavy"]["shared_cost"]["value"] != rows["output-heavy"]["shared_cost"]["value"]
    ), "equal direct spend must not imply equal shared cost once token mixes differ"

    # Conservation still holds even though the split is no longer symmetric.
    total = sum(row["cost"]["value"] for row in rows.values())
    assert total == sum(row["cost_usd_micros"] for row in MIXED_ROWS)
    assert UNASSIGNED not in rows, "the whole pool found a home"
