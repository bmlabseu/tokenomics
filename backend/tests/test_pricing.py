"""Dated pricing lookup: matching, date boundaries, and the never-zero rule."""

from __future__ import annotations

from datetime import date
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command

from pricing import lookup
from pricing.lookup import cost_micros, price_for
from pricing.models import ModelPrice, TokenType, UnpricedModel

pytestmark = pytest.mark.django_db

DAY = date(2026, 6, 1)


@pytest.fixture(autouse=True)
def _clear_price_cache():
    """Both cache layers outlive a test; a stale entry would mask a real miss."""
    cache.clear()
    lookup.invalidate()
    yield
    cache.clear()
    lookup.invalidate()


def make_price(model: str, micros: int, *, valid_from=date(2025, 1, 1), valid_to=None, **kwargs):
    return ModelPrice.objects.create(
        provider="anthropic",
        model=model,
        token_type=kwargs.get("token_type", TokenType.INPUT),
        usd_micros_per_million_tokens=micros,
        valid_from=valid_from,
        valid_to=valid_to,
        source="test",
    )


class TestMatching:
    def test_exact_match_wins_over_pattern(self):
        make_price("claude-opus-4-5*", 5_000_000)
        make_price("claude-opus-4-5-20251101", 4_000_000)

        assert price_for("anthropic", "claude-opus-4-5-20251101", TokenType.INPUT, DAY) == 4_000_000

    def test_prefix_matches_an_unseen_dated_snapshot(self):
        make_price("claude-opus-4-5*", 5_000_000)

        assert price_for("anthropic", "claude-opus-4-5-20260714", TokenType.INPUT, DAY) == 5_000_000

    def test_longest_prefix_wins(self):
        make_price("claude-*", 15_000_000)
        make_price("claude-opus-*", 9_000_000)
        make_price("claude-opus-4-5*", 5_000_000)

        assert price_for("anthropic", "claude-opus-4-5-20251101", TokenType.INPUT, DAY) == 5_000_000

    def test_non_matching_prefix_is_not_used(self):
        make_price("claude-opus-4-5*", 5_000_000)

        assert price_for("anthropic", "claude-sonnet-5", TokenType.INPUT, DAY) is None

    def test_token_types_are_priced_independently(self):
        make_price("claude-opus-5*", 5_000_000, token_type=TokenType.INPUT)
        make_price("claude-opus-5*", 25_000_000, token_type=TokenType.OUTPUT)

        assert price_for("anthropic", "claude-opus-5", TokenType.OUTPUT, DAY) == 25_000_000

    def test_provider_is_part_of_the_key(self):
        make_price("claude-opus-5*", 5_000_000)

        assert price_for("bedrock", "claude-opus-5", TokenType.INPUT, DAY) is None


class TestDateBoundaries:
    def test_valid_from_is_inclusive(self):
        make_price("m*", 1_000_000, valid_from=date(2026, 3, 1))

        assert price_for("anthropic", "m1", TokenType.INPUT, date(2026, 3, 1)) == 1_000_000

    def test_before_valid_from_is_a_miss(self):
        make_price("m*", 1_000_000, valid_from=date(2026, 3, 1))

        assert price_for("anthropic", "m1", TokenType.INPUT, date(2026, 2, 28)) is None

    def test_valid_to_is_exclusive(self):
        make_price("m*", 1_000_000, valid_from=date(2026, 1, 1), valid_to=date(2026, 3, 1))

        assert price_for("anthropic", "m1", TokenType.INPUT, date(2026, 2, 28)) == 1_000_000
        assert price_for("anthropic", "m1", TokenType.INPUT, date(2026, 3, 1)) is None

    def test_a_price_cut_does_not_restate_history(self):
        """The reason the table is dated at all."""
        make_price("m*", 3_000_000, valid_from=date(2026, 1, 1), valid_to=date(2026, 3, 1))
        make_price("m*", 2_000_000, valid_from=date(2026, 3, 1))

        assert price_for("anthropic", "m1", TokenType.INPUT, date(2026, 2, 1)) == 3_000_000
        assert price_for("anthropic", "m1", TokenType.INPUT, date(2026, 4, 1)) == 2_000_000

    def test_an_open_ended_row_covers_the_future(self):
        make_price("m*", 2_000_000, valid_from=date(2026, 1, 1))

        assert price_for("anthropic", "m1", TokenType.INPUT, date(2030, 1, 1)) == 2_000_000


class TestUnknownModels:
    def test_unknown_model_returns_none_not_zero(self):
        assert price_for("anthropic", "claude-nonesuch-9", TokenType.INPUT, DAY) is None

    def test_unknown_model_is_recorded(self):
        price_for("anthropic", "claude-nonesuch-9", TokenType.INPUT, DAY)

        recorded = UnpricedModel.objects.get(provider="anthropic", model="claude-nonesuch-9")
        assert recorded.resolved_at is None
        assert recorded in list(lookup.unpriced_models("anthropic"))

    def test_repeated_misses_do_not_duplicate_rows(self):
        for _ in range(3):
            lookup.invalidate()
            cache.clear()
            price_for("anthropic", "claude-nonesuch-9", TokenType.INPUT, DAY)

        recorded = UnpricedModel.objects.get(model="claude-nonesuch-9")
        assert recorded.lookup_count == 3

    def test_cost_of_an_unknown_model_is_zero_but_flagged(self):
        """Zero on its own is a lie; the flag is what makes it honest."""
        total, missing = cost_micros("anthropic", "claude-nonesuch-9", {"input": 1_000_000}, DAY)

        assert total == 0
        assert missing == ["input"]


class TestCostArithmetic:
    def test_one_million_tokens_costs_the_row_value(self):
        make_price("m*", 3_000_000)

        total, missing = cost_micros("anthropic", "m1", {TokenType.INPUT: 1_000_000}, DAY)
        assert (total, missing) == (3_000_000, [])

    def test_partial_tokens_round_half_up(self):
        make_price("m*", 3_000_000)

        # 1 token at $3/MTok is 3 micros exactly; 5 tokens is 15.
        total, _ = cost_micros("anthropic", "m1", {TokenType.INPUT: 5}, DAY)
        assert total == 15

    def test_sums_across_token_types(self):
        make_price("m*", 3_000_000, token_type=TokenType.INPUT)
        make_price("m*", 15_000_000, token_type=TokenType.OUTPUT)

        total, missing = cost_micros(
            "anthropic",
            "m1",
            {TokenType.INPUT: 1_000_000, TokenType.OUTPUT: 100_000},
            DAY,
        )
        assert (total, missing) == (3_000_000 + 1_500_000, [])

    def test_a_missing_token_type_makes_the_total_a_floor(self):
        make_price("m*", 3_000_000, token_type=TokenType.INPUT)

        total, missing = cost_micros(
            "anthropic",
            "m1",
            {TokenType.INPUT: 1_000_000, TokenType.CACHE_READ: 1_000_000},
            DAY,
        )
        assert total == 3_000_000
        assert missing == [TokenType.CACHE_READ]

    def test_zero_counts_are_not_looked_up(self):
        total, missing = cost_micros("anthropic", "claude-nonesuch-9", {"input": 0}, DAY)

        assert (total, missing) == (0, [])
        assert not UnpricedModel.objects.exists()


class TestSeedPrices:
    def test_loads_the_shipped_fixture(self):
        call_command("seed_prices", stdout=StringIO())

        # $5.00/MTok input for Opus 4.5, reached through the prefix pattern.
        assert price_for("anthropic", "claude-opus-4-5-20251101", TokenType.INPUT, DAY) == 5_000_000
        assert (
            price_for("anthropic", "claude-opus-4-5-20251101", TokenType.OUTPUT, DAY) == 25_000_000
        )

    def test_decimal_prices_survive_the_conversion(self):
        call_command("seed_prices", stdout=StringIO())

        # $0.80/MTok would be 799999.99 through a binary float.
        assert price_for("anthropic", "claude-haiku-3-5-20241022", TokenType.INPUT, DAY) == 800_000
        assert price_for("anthropic", "claude-sonnet-4-6", TokenType.CACHE_READ, DAY) == 300_000

    def test_cache_write_tiers_are_distinct(self):
        call_command("seed_prices", stdout=StringIO())

        assert price_for("anthropic", "claude-opus-5", TokenType.CACHE_CREATION, DAY) == 6_250_000
        assert (
            price_for("anthropic", "claude-opus-5", TokenType.CACHE_CREATION_1H, DAY) == 10_000_000
        )

    def test_generations_with_different_prices_stay_separate(self):
        """The trap the per-family patterns exist to avoid."""
        call_command("seed_prices", stdout=StringIO())

        assert (
            price_for("anthropic", "claude-opus-4-1-20250805", TokenType.INPUT, DAY) == 15_000_000
        )
        assert price_for("anthropic", "claude-opus-4-5-20251101", TokenType.INPUT, DAY) == 5_000_000
        assert price_for("anthropic", "claude-sonnet-5", TokenType.INPUT, DAY) == 2_000_000
        assert price_for("anthropic", "claude-sonnet-4-6", TokenType.INPUT, DAY) == 3_000_000

    def test_is_idempotent(self):
        call_command("seed_prices", stdout=StringIO())
        before = ModelPrice.objects.count()
        call_command("seed_prices", stdout=StringIO())

        assert ModelPrice.objects.count() == before

    def test_dry_run_writes_nothing(self):
        call_command("seed_prices", "--dry-run", stdout=StringIO())

        assert not ModelPrice.objects.exists()

    def test_resolves_models_recorded_while_unpriced(self):
        price_for("anthropic", "claude-opus-4-5-20251101", TokenType.INPUT, DAY)
        assert lookup.unpriced_models("anthropic").count() == 1

        call_command("seed_prices", stdout=StringIO())

        assert lookup.unpriced_models("anthropic").count() == 0


class TestNormalizationLadder:
    """Vendor ids that miss the raw exact/prefix lookup but are a pinned,
    dated or gateway-namespaced spelling of a model we do price."""

    def test_date_stamped_id_resolves_to_the_undated_row(self):
        make_price("claude-opus-4-5", 5_000_000)

        assert price_for("anthropic", "claude-opus-4-5-20260115", TokenType.INPUT, DAY) == 5_000_000

    def test_at_pin_strips(self):
        make_price("gpt-5.2", 2_000_000)

        assert price_for("anthropic", "gpt-5.2@pin", TokenType.INPUT, DAY) == 2_000_000

    def test_namespace_peels_one_level(self):
        make_price("grok-4.6", 3_000_000)

        assert price_for("anthropic", "x-ai/grok-4.6", TokenType.INPUT, DAY) == 3_000_000

    def test_namespace_peels_repeatedly(self):
        make_price("claude-opus-4.5", 5_000_000)

        assert (
            price_for("anthropic", "openrouter/anthropic/claude-opus-4.5", TokenType.INPUT, DAY)
            == 5_000_000
        )

    def test_exact_row_beats_a_peeled_match(self):
        make_price("openrouter/anthropic/claude-opus-4.5", 9_000_000)
        make_price("claude-opus-4.5", 5_000_000)

        assert (
            price_for("anthropic", "openrouter/anthropic/claude-opus-4.5", TokenType.INPUT, DAY)
            == 9_000_000
        )

    def test_router_pseudo_model_stays_unpriced(self):
        """`vendor/auto` must not peel down to a priced guess, even when a row
        for the bare 'auto' segment happens to exist."""
        make_price("auto", 1_000_000)

        assert price_for("anthropic", "vendor/auto", TokenType.INPUT, DAY) is None

    def test_unpriced_model_records_the_original_spelling(self):
        """Telemetry spelling stays visible even though the ladder tried
        several normalised forms internally."""
        price_for(
            "anthropic", "openrouter/totally-unknown-vendor/model-x-20260115", TokenType.INPUT, DAY
        )

        recorded = UnpricedModel.objects.get(
            provider="anthropic", model="openrouter/totally-unknown-vendor/model-x-20260115"
        )
        assert recorded.resolved_at is None


def test_cache_returns_the_same_answer_as_the_database():
    make_price("m*", 3_000_000)

    first = price_for("anthropic", "m1", TokenType.INPUT, DAY)
    ModelPrice.objects.all().delete()
    second = price_for("anthropic", "m1", TokenType.INPUT, DAY)

    assert first == second == 3_000_000
