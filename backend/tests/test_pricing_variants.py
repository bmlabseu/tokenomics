"""Fast mode, batch, and data residency.

Three modifiers that change what a request costs, and none of them were priced.
A fast-mode Opus request bills double the standard output rate, so pricing it
as standard understates precisely the most expensive traffic a customer has.

The split matters: fast mode is a different *rate table*, because Anthropic
publishes it as one and because the caching multipliers then apply on top of
it. Batch and data residency are *multipliers*, because they scale every model
uniformly and a row per combination would be an unverifiable explosion.
"""

from __future__ import annotations

from datetime import date

import pytest

from pricing.lookup import cost_micros, invalidate
from pricing.models import ModelPrice, TokenType

pytestmark = pytest.mark.django_db

ON = date(2026, 8, 18)
MTOK = {"input": 1_000_000, "output": 1_000_000, "cache_read": 0, "cache_creation": 0}


@pytest.fixture(autouse=True)
def prices(db):
    """Published Opus 5 rates, standard and fast."""
    rows = [
        ("", TokenType.INPUT, 5_000_000),
        ("", TokenType.OUTPUT, 25_000_000),
        ("", TokenType.CACHE_READ, 500_000),
        ("fast", TokenType.INPUT, 10_000_000),
        ("fast", TokenType.OUTPUT, 50_000_000),
        # 0.1x the fast input rate, per the documented caching multiplier.
        ("fast", TokenType.CACHE_READ, 1_000_000),
    ]
    for variant, token_type, micros in rows:
        ModelPrice.objects.create(
            provider="anthropic",
            model="claude-opus-5*",
            token_type=token_type,
            variant=variant,
            usd_micros_per_million_tokens=micros,
            valid_from=date(2026, 1, 1),
            source="https://platform.claude.com/docs/en/about-claude/pricing",
        )
    invalidate()


def usd(**kwargs) -> float:
    micros, missing = cost_micros("anthropic", "claude-opus-5", MTOK, ON, **kwargs)
    assert missing == [], f"unpriced: {missing}"
    return micros / 1e6


def test_standard_is_the_published_rate():
    assert usd() == 30.00


def test_fast_mode_uses_its_own_table_not_a_multiplier():
    """Opus fast is $10/$50, which is 2x output but only 2x input as well."""
    assert usd(variant="fast") == 60.00


def test_batch_is_half_price():
    assert usd(service_tier="batch") == 15.00


def test_us_data_residency_adds_ten_percent():
    assert usd(inference_geo="us") == 33.00


def test_modifiers_stack_on_top_of_the_fast_table():
    """Data residency multiplies fast pricing, not standard pricing."""
    assert usd(variant="fast", inference_geo="us") == 66.00


def test_batch_and_residency_compose():
    assert usd(service_tier="batch", inference_geo="us") == 16.50


def test_global_inference_is_standard():
    """ "global" is the default and carries no premium."""
    assert usd(inference_geo="global") == usd()


def test_an_unknown_modifier_does_not_silently_scale():
    """A tier we have never seen must not invent a discount."""
    assert usd(service_tier="something-new") == usd()


def test_a_model_without_a_fast_table_falls_back_rather_than_vanishing():
    """Fast mode is Opus-only; other models are not free when speed is set."""
    ModelPrice.objects.create(
        provider="anthropic",
        model="claude-sonnet-5*",
        token_type=TokenType.INPUT,
        usd_micros_per_million_tokens=2_000_000,
        valid_from=date(2026, 1, 1),
        source="test",
    )
    invalidate()

    micros, missing = cost_micros(
        "anthropic",
        "claude-sonnet-5",
        {"input": 1_000_000},
        ON,
        variant="fast",
    )

    assert missing == [], "a missing fast table must not read as an unpriced model"
    assert micros == 2_000_000


def test_the_rounding_happens_once_when_modifiers_stack():
    """Three sequential roundings would bias every row; one does not."""
    micros, _ = cost_micros(
        "anthropic", "claude-opus-5", {"input": 3}, ON, service_tier="batch", inference_geo="us"
    )
    # 3 tokens x $5/MTok x 0.5 x 1.1 = 8.25 micros -> 8 after one round-half-up.
    assert micros == 8


def test_a_standard_lookup_is_not_served_the_fast_rate():
    """The cache key includes the variant; without it the first lookup wins."""
    assert usd(variant="fast") == 60.00
    assert usd() == 30.00, "a cached fast rate leaked into the standard lookup"
