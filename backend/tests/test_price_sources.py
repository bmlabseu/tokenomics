"""`pricing.sources`: the three live price-book parsers, and `fetch_all`.

Nothing here touches the network -- these tests feed hand-built documents
through the parsers the same way `test_price_sheets.py` treats the shipped
fixtures as data. The parsers were previously untested even though their
output feeds directly into `reconcile()`, so a parsing bug (a dropped field, a
float rounding error, a `~` self-listing counted as a second opinion) would
have surfaced only as a wrong price on a live dashboard.
"""

from __future__ import annotations

from pricing.models import TokenType
from pricing.sources import (
    fetch_all,
    normalise_openrouter_id,
    parse_litellm,
    parse_models_dev,
    parse_openrouter,
)

INPUT = str(TokenType.INPUT)
OUTPUT = str(TokenType.OUTPUT)
CACHE_READ = str(TokenType.CACHE_READ)
CACHE_CREATION = str(TokenType.CACHE_CREATION)
CACHE_CREATION_1H = str(TokenType.CACHE_CREATION_1H)
REASONING = str(TokenType.REASONING)


class TestParseLiteLLM:
    def test_decimal_exactness_survives_the_conversion(self):
        """$0.0000008/token is $0.80/MTok -- 799999.99 through a binary float."""
        document = {
            "claude-haiku": {"litellm_provider": "anthropic", "input_cost_per_token": 0.0000008}
        }

        prices = parse_litellm(document)

        assert prices[("anthropic", "claude-haiku", INPUT)] == 800_000

    def test_all_six_fields_are_read(self):
        document = {
            "claude-opus-5": {
                "litellm_provider": "anthropic",
                "input_cost_per_token": 0.000005,
                "output_cost_per_token": 0.000025,
                "cache_read_input_token_cost": 0.0000005,
                "cache_creation_input_token_cost": 0.00000625,
                "cache_creation_input_token_cost_above_1hr": 0.00001,
                "output_cost_per_reasoning_token": 0.000025,
            }
        }

        prices = parse_litellm(document)

        assert prices[("anthropic", "claude-opus-5", INPUT)] == 5_000_000
        assert prices[("anthropic", "claude-opus-5", OUTPUT)] == 25_000_000
        assert prices[("anthropic", "claude-opus-5", CACHE_READ)] == 500_000
        assert prices[("anthropic", "claude-opus-5", CACHE_CREATION)] == 6_250_000
        assert prices[("anthropic", "claude-opus-5", CACHE_CREATION_1H)] == 10_000_000
        assert prices[("anthropic", "claude-opus-5", REASONING)] == 25_000_000

    def test_provider_aliasing_maps_onto_our_vocabulary(self):
        document = {
            "gemini-2.5-pro": {"litellm_provider": "gemini", "input_cost_per_token": 0.0000012}
        }

        prices = parse_litellm(document)

        assert ("google", "gemini-2.5-pro", INPUT) in prices
        assert ("gemini", "gemini-2.5-pro", INPUT) not in prices

    def test_a_slash_prefixed_model_id_is_skipped(self):
        """A hosting-prefixed id (`vertex_ai/claude-3-opus`) is not the vendor's
        own model id -- keeping it would fragment one model's prices across as
        many rows as it has hosting prefixes."""
        document = {
            "vertex_ai/claude-3-opus": {
                "litellm_provider": "anthropic",
                "input_cost_per_token": 0.000005,
            }
        }

        assert parse_litellm(document) == {}

    def test_an_unrecognised_provider_is_dropped(self):
        document = {"m": {"litellm_provider": "~anthropic", "input_cost_per_token": 0.000005}}

        assert parse_litellm(document) == {}

    def test_a_non_dict_entry_is_ignored_rather_than_raising(self):
        assert parse_litellm({"sample_spec": "not a model"}) == {}

    def test_a_zero_or_missing_price_is_not_recorded(self):
        document = {
            "m": {
                "litellm_provider": "anthropic",
                "input_cost_per_token": 0,
                "output_cost_per_token": None,
            }
        }

        assert parse_litellm(document) == {}


class TestParseModelsDev:
    def test_costs_are_already_per_million_tokens(self):
        document = {
            "anthropic": {
                "models": {
                    "claude-opus-5": {
                        "cost": {"input": 5, "output": 25, "cache_read": 0.5, "cache_write": 6.25}
                    }
                }
            }
        }

        prices = parse_models_dev(document)

        assert prices[("anthropic", "claude-opus-5", INPUT)] == 5_000_000
        assert prices[("anthropic", "claude-opus-5", OUTPUT)] == 25_000_000
        assert prices[("anthropic", "claude-opus-5", CACHE_READ)] == 500_000
        assert prices[("anthropic", "claude-opus-5", CACHE_CREATION)] == 6_250_000

    def test_provider_aliasing_applies_here_too(self):
        document = {"moonshotai": {"models": {"kimi-k2": {"cost": {"input": 0.6, "output": 2.5}}}}}

        prices = parse_models_dev(document)

        assert ("moonshot", "kimi-k2", INPUT) in prices

    def test_missing_models_key_does_not_raise(self):
        assert parse_models_dev({"anthropic": {}}) == {}

    def test_a_non_dict_provider_entry_is_ignored(self):
        assert parse_models_dev({"anthropic": "not a dict"}) == {}


class TestNormaliseOpenrouterId:
    def test_a_plain_provider_slash_model_id_normalises(self):
        assert normalise_openrouter_id("anthropic/claude-opus-4.5") == (
            "anthropic",
            "claude-opus-4-5",
        )

    def test_a_colon_variant_suffix_is_dropped_entirely(self):
        """`:free` and `:batch` are the same model at a different rate; letting
        them collide with the standard listing would halve the agreed price."""
        assert normalise_openrouter_id("anthropic/claude-opus-4.5:free") is None

    def test_a_self_listing_is_dropped(self):
        assert normalise_openrouter_id("~anthropic/claude-opus-4.5") is None

    def test_no_slash_is_not_a_model_id(self):
        assert normalise_openrouter_id("claude-opus-4.5") is None


class TestParseOpenrouter:
    def test_prices_land_on_our_token_types(self):
        document = {
            "data": [
                {
                    "id": "anthropic/claude-opus-4.5",
                    "pricing": {
                        "prompt": "0.000005",
                        "completion": "0.000025",
                        "input_cache_read": "0.0000005",
                        "input_cache_write": "0.00000625",
                        "input_cache_write_1h": "0.00001",
                        "internal_reasoning": "0.000025",
                    },
                }
            ]
        }

        prices = parse_openrouter(document)

        assert prices[("anthropic", "claude-opus-4-5", INPUT)] == 5_000_000
        assert prices[("anthropic", "claude-opus-4-5", OUTPUT)] == 25_000_000
        assert prices[("anthropic", "claude-opus-4-5", CACHE_CREATION_1H)] == 10_000_000

    def test_a_free_variant_is_not_counted_as_the_standard_listing(self):
        document = {
            "data": [
                {
                    "id": "anthropic/claude-opus-4.5:free",
                    "pricing": {"prompt": "0", "completion": "0"},
                }
            ]
        }

        assert parse_openrouter(document) == {}

    def test_the_byok_negative_one_sentinel_is_dropped_not_recorded_as_a_price(self):
        """OpenRouter quotes -1 for a bring-your-own-key listing with no rate of
        its own. `_micros_per_million`'s `amount <= 0` guard already drops it;
        this pins that behaviour so a future refactor cannot silently start
        treating -1 as a real (deeply negative) price."""
        document = {
            "data": [{"id": "openai/gpt-5", "pricing": {"prompt": "-1", "completion": "-1"}}]
        }

        assert parse_openrouter(document) == {}

    def test_self_listings_do_not_appear_at_all(self):
        document = {
            "data": [
                {"id": "~anthropic/claude-opus-4.5", "pricing": {"prompt": "0.000005"}},
            ]
        }

        assert parse_openrouter(document) == {}


class TestFetchAll:
    def test_every_source_is_attempted(self, monkeypatch):
        from pricing import sources

        for name in sources.FETCHERS:
            monkeypatch.setitem(
                sources.FETCHERS, name, lambda client, n=name: sources.PriceBook(n, "url", {})
            )

        books, failures = fetch_all()

        assert {b.source for b in books} == set(sources.FETCHERS)
        assert failures == {}

    def test_one_source_failing_does_not_stop_the_others(self, monkeypatch):
        from pricing import sources

        def boom(client):
            raise RuntimeError("network is down")

        monkeypatch.setitem(sources.FETCHERS, "litellm", boom)
        monkeypatch.setitem(
            sources.FETCHERS,
            "models.dev",
            lambda client: sources.PriceBook("models.dev", "url", {}),
        )
        monkeypatch.setitem(
            sources.FETCHERS,
            "openrouter",
            lambda client: sources.PriceBook("openrouter", "url", {}),
        )

        books, failures = fetch_all()

        assert {b.source for b in books} == {"models.dev", "openrouter"}
        assert failures == {"litellm": "network is down"}

    def test_every_source_failing_returns_no_books_and_every_failure(self, monkeypatch):
        from pricing import sources

        for name in sources.FETCHERS:
            monkeypatch.setitem(
                sources.FETCHERS,
                name,
                lambda client, n=name: (_ for _ in ()).throw(RuntimeError(f"{n} down")),
            )

        books, failures = fetch_all()

        assert books == []
        assert set(failures) == set(sources.FETCHERS)

    def test_names_parameter_scopes_to_a_subset(self, monkeypatch):
        from pricing import sources

        monkeypatch.setitem(
            sources.FETCHERS, "litellm", lambda client: sources.PriceBook("litellm", "url", {})
        )

        books, failures = fetch_all(names=["litellm"])

        assert [b.source for b in books] == ["litellm"]
        assert failures == {}
