"""`pricing.reconcile.reconcile()` and `record()`.

The regression this file exists for: `record()` used to filter and
`update_or_create` without `variant`, so a nightly run reconciling the
*standard* rate for a model that also has an open `variant="fast"` row (the
shipped Anthropic fixture ships exactly this shape) could match the fast row
as `current`, overwrite its price with the standard rate, and leave
`variant="fast"` sitting on a row that no longer charges the fast rate. Wrong,
not missing -- the worse of the two failure modes `reconcile.py`'s module
docstring names.
"""

from __future__ import annotations

from datetime import date

import pytest

from pricing.models import ModelPrice, TokenType
from pricing.reconcile import Outcome, Skip, SourcePrice, audit, reconcile, record

pytestmark = pytest.mark.django_db

DAY = date(2026, 6, 1)
LATER = date(2026, 7, 1)


def agreed_outcome(micros: int, *, sources_=("litellm", "models.dev")) -> Outcome:
    return Outcome(Skip.AGREED, micros, tuple(sorted(sources_)), dict.fromkeys(sources_, micros))


def make_row(model="claude-opus-5", token_type=TokenType.INPUT, variant="", micros=5_000_000, **kw):
    return ModelPrice.objects.create(
        provider="anthropic",
        model=model,
        token_type=token_type,
        variant=variant,
        usd_micros_per_million_tokens=micros,
        valid_from=kw.pop("valid_from", DAY),
        valid_to=kw.pop("valid_to", None),
        source="test",
        **kw,
    )


class TestVariantIsolation:
    """The regression itself: a standard-rate write must never touch a fast row."""

    def test_a_standard_rate_record_does_not_overwrite_an_open_fast_row(self):
        fast = make_row(variant="fast", micros=10_000_000, valid_from=DAY)

        record(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(5_000_000),
            on_date=DAY,
            variant="",
        )

        fast.refresh_from_db()
        assert fast.usd_micros_per_million_tokens == 10_000_000, (
            "the fast row's price must be untouched by a standard-rate write"
        )
        assert fast.variant == "fast"

        standard = ModelPrice.objects.get(
            provider="anthropic", model="claude-opus-5", token_type=TokenType.INPUT, variant=""
        )
        assert standard.usd_micros_per_million_tokens == 5_000_000

    def test_same_day_replace_is_scoped_to_its_own_variant(self):
        """Both rows open the same day: replacing one must not touch the other."""
        fast = make_row(variant="fast", micros=10_000_000, valid_from=DAY)
        standard = make_row(variant="", micros=5_000_000, valid_from=DAY)

        outcome = record(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(6_000_000),
            on_date=DAY,
            variant="",
        )

        assert outcome == "created"
        standard.refresh_from_db()
        fast.refresh_from_db()
        assert standard.usd_micros_per_million_tokens == 6_000_000
        assert fast.usd_micros_per_million_tokens == 10_000_000, "same-day replace leaked variants"

    def test_close_and_open_is_scoped_to_its_own_variant(self):
        """A later date: the standard row closes and reopens; fast stays open."""
        fast = make_row(variant="fast", micros=10_000_000, valid_from=DAY)
        standard = make_row(variant="", micros=5_000_000, valid_from=DAY)

        outcome = record(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(7_000_000),
            on_date=LATER,
            variant="",
        )

        assert outcome == "superseded"
        standard.refresh_from_db()
        fast.refresh_from_db()

        assert standard.valid_to == LATER
        assert fast.valid_to is None, "closing the standard row must not close the fast one"

        new_standard = ModelPrice.objects.get(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            variant="",
            valid_from=LATER,
        )
        assert new_standard.usd_micros_per_million_tokens == 7_000_000

    def test_a_fast_rate_record_does_not_touch_the_standard_row(self):
        """The bug is symmetric: reconciling a variant must not clobber standard."""
        standard = make_row(variant="", micros=5_000_000, valid_from=DAY)

        record(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(10_000_000),
            on_date=DAY,
            variant="fast",
        )

        standard.refresh_from_db()
        assert standard.usd_micros_per_million_tokens == 5_000_000
        assert ModelPrice.objects.get(variant="fast").usd_micros_per_million_tokens == 10_000_000


class TestRecordTransitions:
    def test_unchanged_when_the_price_did_not_move(self):
        make_row(micros=5_000_000, valid_from=DAY)

        outcome = record(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(5_000_000),
            on_date=LATER,
            variant="",
        )

        assert outcome == "unchanged"
        assert ModelPrice.objects.count() == 1

    def test_created_when_there_was_no_prior_row(self):
        outcome = record(
            provider="anthropic",
            model="claude-sonnet-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(2_000_000),
            on_date=DAY,
            variant="",
        )

        assert outcome == "created"
        row = ModelPrice.objects.get(model="claude-sonnet-5")
        assert row.valid_from == DAY
        assert row.valid_to is None

    def test_superseded_closes_the_old_row_and_opens_a_new_one(self):
        old = make_row(micros=5_000_000, valid_from=DAY)

        outcome = record(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(6_000_000),
            on_date=LATER,
            variant="",
        )

        assert outcome == "superseded"
        old.refresh_from_db()
        assert old.valid_to == LATER
        new = ModelPrice.objects.get(valid_from=LATER)
        assert new.usd_micros_per_million_tokens == 6_000_000
        assert new.valid_to is None

    def test_raises_when_the_outcome_did_not_reach_agreement(self):
        with pytest.raises(ValueError):
            record(
                provider="anthropic",
                model="claude-opus-5",
                token_type=TokenType.INPUT,
                outcome=Outcome(Skip.NO_AGREEMENT, None, (), {}),
                on_date=DAY,
                variant="",
            )


class TestAuditBlob:
    def test_audit_records_every_source_and_the_chosen_one(self):
        outcome = agreed_outcome(5_000_000, sources_=("litellm", "openrouter"))

        blob = outcome.audit()

        assert blob["chosen"] == 5_000_000
        assert blob["agreed"] == ["litellm", "openrouter"]
        assert blob["quoted"] == {"litellm": 5_000_000, "openrouter": 5_000_000}
        assert "reconciled_at" in blob

    def test_a_recorded_row_carries_its_own_audit_blob(self):
        record(
            provider="anthropic",
            model="claude-opus-5",
            token_type=TokenType.INPUT,
            outcome=agreed_outcome(5_000_000),
            on_date=DAY,
            variant="",
            source="reconciled from litellm, models.dev",
        )

        row = ModelPrice.objects.get(model="claude-opus-5")
        assert row.source_prices["chosen"] == 5_000_000
        assert row.source == "reconciled from litellm, models.dev"

    def test_audit_helper_matches_outcome_audit(self):
        """Same shape from both call sites, modulo the wall-clock timestamp."""
        direct = audit({"a": 1}, ["a"], 1)
        via_outcome = Outcome(Skip.AGREED, 1, ("a",), {"a": 1}).audit()

        assert direct.keys() == via_outcome.keys()
        for key in direct:
            if key != "reconciled_at":
                assert direct[key] == via_outcome[key]


class TestReconcile:
    def test_no_sources_at_all(self):
        outcome = reconcile([])
        assert outcome.reason == Skip.NO_SOURCES
        assert not outcome.accepted

    def test_a_single_usable_quote_is_not_enough(self):
        outcome = reconcile([SourcePrice("litellm", 5_000_000)])
        assert outcome.reason == Skip.SINGLE_SOURCE
        assert not outcome.accepted

    def test_a_zero_quote_does_not_count_as_a_source(self):
        """A zero is an absent price, not a free model -- two zeros must not agree."""
        outcome = reconcile(
            [SourcePrice("litellm", 0), SourcePrice("models.dev", 0), SourcePrice("openrouter", 0)]
        )
        assert outcome.reason == Skip.NO_SOURCES

    def test_two_far_apart_quotes_do_not_agree(self):
        outcome = reconcile(
            [SourcePrice("litellm", 5_000_000), SourcePrice("models.dev", 9_000_000)]
        )
        assert outcome.reason == Skip.NO_AGREEMENT
        assert not outcome.accepted

    def test_two_quotes_within_tolerance_agree(self):
        outcome = reconcile(
            [SourcePrice("litellm", 5_000_000), SourcePrice("models.dev", 5_010_000)],
            tolerance=0.01,
        )
        assert outcome.accepted
        assert set(outcome.agreed) == {"litellm", "models.dev"}

    def test_the_chosen_price_is_the_lower_median_of_the_largest_cluster(self):
        """Three quotes agreeing, one far off: the outlier must not shift the pick."""
        outcome = reconcile(
            [
                SourcePrice("litellm", 5_000_000),
                SourcePrice("models.dev", 5_005_000),
                SourcePrice("openrouter", 5_010_000),
                SourcePrice("outlier", 20_000_000),
            ]
        )
        assert outcome.accepted
        # Lower median of the sorted 3-way cluster [5.000, 5.005, 5.010] is 5.005.
        assert outcome.micros_per_million == 5_005_000
        assert "outlier" not in outcome.agreed

    def test_a_tolerance_edge_case_is_inclusive(self):
        """Exactly at the tolerance boundary still agrees."""
        outcome = reconcile(
            [SourcePrice("litellm", 1_000_000), SourcePrice("models.dev", 1_010_000)],
            tolerance=0.01,
        )
        assert outcome.accepted

    def test_just_over_the_tolerance_boundary_does_not_agree(self):
        outcome = reconcile(
            [SourcePrice("litellm", 1_000_000), SourcePrice("models.dev", 1_010_001)],
            tolerance=0.01,
        )
        assert outcome.reason == Skip.NO_AGREEMENT

    def test_ties_prefer_the_cheaper_window(self):
        """Two clusters of equal size: the cheaper one wins, erring low."""
        outcome = reconcile(
            [
                SourcePrice("a", 1_000_000),
                SourcePrice("b", 1_005_000),
                SourcePrice("c", 9_000_000),
                SourcePrice("d", 9_005_000),
            ],
            tolerance=0.01,
        )
        assert outcome.accepted
        assert outcome.micros_per_million == 1_000_000
