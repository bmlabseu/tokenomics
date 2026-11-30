"""Repository and pull-request detail, and the seat framing in particular.

When everyone who touched the work is on a subscription, nothing was invoiced.
Reporting the derived figure as spend would claim money that never moved;
reporting zero would throw away the only number that makes the seat decision
reviewable. Both travel, and these tests pin that they stay separate.
"""

from __future__ import annotations

import pytest

from analytics import detail

pytestmark = pytest.mark.django_db


def row(**kwargs) -> dict:
    base = {
        "developer_id": "1",
        "user_email": "dev@example.test",
        "model": "claude-opus-5",
        "sessions": 1,
        "requests": 10,
        "cost_usd_micros": 1_000_000,
        "cost_metered_micros": 0,
        "cost_seat_micros": 1_000_000,
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 900,
    }
    return base | kwargs


def test_seat_covered_work_reports_no_billed_cost():
    """Nothing was invoiced, so `billed` must not claim otherwise."""
    out = detail._assemble([row()])

    assert out["billed_cost"]["value"] == 0
    assert out["seat_covered_cost"]["value"] == 1_000_000
    assert out["everyone_on_seats"] is True


def test_the_saving_is_kept_rather_than_collapsed_to_zero():
    """It is the answer to "was the seat worth buying"."""
    out = detail._assemble([row(cost_seat_micros=42_000_000)])

    assert out["seat_covered_cost"]["value"] == 42_000_000


def test_metered_and_seat_never_merge():
    """A mixed team's total must not imply one invoice."""
    out = detail._assemble(
        [
            row(developer_id="1", cost_metered_micros=0, cost_seat_micros=5_000_000),
            row(developer_id="2", cost_metered_micros=3_000_000, cost_seat_micros=0),
        ]
    )

    assert out["billed_cost"]["value"] == 3_000_000
    assert out["seat_covered_cost"]["value"] == 5_000_000
    assert out["everyone_on_seats"] is False, "one person is paying per token"


def test_one_api_customer_disqualifies_the_whole_saving_claim():
    out = detail._assemble(
        [
            row(developer_id="1", cost_metered_micros=0, cost_seat_micros=1),
            row(developer_id="2", cost_metered_micros=1, cost_seat_micros=0),
        ]
    )

    assert out["everyone_on_seats"] is False


def test_contributors_are_ranked_by_what_they_spent():
    out = detail._assemble(
        [
            row(developer_id="quiet", cost_seat_micros=1),
            row(developer_id="loud", cost_seat_micros=9_000_000),
        ]
    )

    assert [c["developer_id"] for c in out["contributors"]] == ["loud", "quiet"]


def test_an_incidental_model_is_not_listed_beside_the_one_that_did_the_work():
    """A few auxiliary tokens is not "this repo uses two models".

    Incidental means little spend *and* few calls. The request counts matter as
    much as the costs here: a model that ran a fifth of the calls is not
    auxiliary however cheap it was, which is the case below this one.
    """
    out = detail._assemble(
        [
            row(model="claude-opus-5", cost_usd_micros=1_000_000, requests=200),
            row(model="claude-haiku-4-5", cost_usd_micros=1_000, requests=2),
        ]
    )

    assert out["models"] == ["claude-opus-5"]


def test_a_cheap_model_that_did_a_real_share_of_the_calls_is_listed():
    """Judged on spend alone the cheap half of a mixed shop disappears.

    Two hundred Mistral calls against eight hundred Opus ones is a team running
    two vendors, however little the Mistral ones cost. Which models a team uses
    and which models cost it money are different questions, and this column is
    read for the first.
    """
    out = detail._assemble(
        [
            row(model="claude-opus-5", cost_usd_micros=1_000_000, requests=800),
            row(model="mistral-large-2512", cost_usd_micros=6_000, requests=200),
        ]
    )

    assert out["models"] == ["claude-opus-5", "mistral-large-2512"]


def test_a_genuinely_mixed_repository_lists_both():
    out = detail._assemble(
        [
            row(model="claude-opus-5", cost_usd_micros=600_000),
            row(model="mistral-large", cost_usd_micros=400_000),
        ]
    )

    assert out["models"] == ["claude-opus-5", "mistral-large"]


def test_tokens_include_cache_reads_because_they_dominate():
    out = detail._assemble([row(input_tokens=1, output_tokens=2, cache_read_tokens=997)])

    assert out["tokens"]["total"]["value"] == 1000
    assert out["tokens"]["cache_read"]["value"] == 997


def test_no_activity_makes_no_saving_claim():
    out = detail._assemble([])

    assert out["contributors"] == []
    assert out["everyone_on_seats"] is False, "an empty repo has not saved anyone anything"
