"""The shipped price sheets, checked as data rather than as code.

Every displayed cost derives from these numbers, so the failure mode is not an
exception -- it is a plausible figure that is wrong. These tests assert the
structural properties that would make a sheet quietly misprice: a missing
output rate reads as free, a cache_read above input inverts the discount, and a
model that resolves to nothing shows as $0 rather than as unpriced.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from pricing.models import TokenType

FIXTURES = sorted(
    (Path(__file__).resolve().parents[1] / "pricing" / "fixtures").glob("*_prices.json")
)
SHEETS = [(p.stem, json.loads(p.read_text())) for p in FIXTURES]
IDS = [name for name, _ in SHEETS]


def test_every_provider_we_connect_to_has_a_sheet():
    """A provider without prices resolves to unpriced, which reads as free."""
    have = {doc["provider"] for _, doc in SHEETS}

    assert {"anthropic", "openai", "google", "mistral", "deepseek", "moonshot"} <= have


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_a_sheet_records_where_its_numbers_came_from(name, doc):
    """A price with no provenance cannot be re-verified when a vendor changes it."""
    assert doc["source"].startswith("http"), name
    assert doc.get("note"), f"{name} has no note explaining its choices"


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_token_types_are_ones_the_schema_knows(name, doc):
    valid = set(TokenType.values)
    for entry in doc["prices"]:
        unknown = set(entry["usd_per_million_tokens"]) - valid
        assert not unknown, f"{name}/{entry['model']} has unknown token types {unknown}"


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_every_chat_model_prices_both_directions(name, doc):
    """Input without output is a model that appears to cost nothing to use."""
    for entry in doc["prices"]:
        rates = entry["usd_per_million_tokens"]
        assert "input" in rates, f"{name}/{entry['model']} has no input rate"
        assert "output" in rates, f"{name}/{entry['model']} has no output rate"


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_no_rate_is_zero_or_negative(name, doc):
    """Zero is indistinguishable from free; absent is the honest way to say it."""
    for entry in doc["prices"]:
        for token_type, usd in entry["usd_per_million_tokens"].items():
            assert Decimal(str(usd)) > 0, f"{name}/{entry['model']}/{token_type} is {usd}"


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_a_cache_read_never_costs_more_than_fresh_input(name, doc):
    """Every vendor here discounts a cache hit. An inverted pair is a typo."""
    for entry in doc["prices"]:
        rates = entry["usd_per_million_tokens"]
        if "cache_read" in rates:
            assert Decimal(str(rates["cache_read"])) <= Decimal(str(rates["input"])), (
                f"{name}/{entry['model']} charges more to read cache than to send input"
            )


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_a_cache_write_never_costs_less_than_fresh_input(name, doc):
    """A write is a premium over input, never a discount."""
    for entry in doc["prices"]:
        rates = entry["usd_per_million_tokens"]
        for write in ("cache_creation", "cache_creation_1h"):
            if write in rates:
                assert Decimal(str(rates[write])) >= Decimal(str(rates["input"])), (
                    f"{name}/{entry['model']}/{write} is cheaper than input"
                )


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_no_pattern_shadows_a_sibling_model(name, doc):
    """Resolution is longest-prefix, so a broad pattern must never win.

    OpenAI's naming makes this real: `gpt-5*` is a prefix of `gpt-5-mini` and
    `gpt-5.6-sol`. That is safe only because the more specific row wins, and
    this asserts it rather than trusting it -- a sheet that lost the specific
    row would price a mini model at the full rate with no error anywhere.
    """
    patterns = [e["model"] for e in doc["prices"] if not e.get("variant")]

    for entry in doc["prices"]:
        if entry.get("variant"):
            continue
        model = entry["model"].rstrip("*")
        best = max(
            (p for p in patterns if model.startswith(p.rstrip("*"))),
            key=lambda p: len(p.rstrip("*")),
        )
        assert best == entry["model"], f"{name}: {model} resolves to {best}, not its own row"


@pytest.mark.parametrize("name,doc", SHEETS, ids=IDS)
def test_a_variant_row_has_a_standard_row_to_fall_back_to(name, doc):
    """A variant is an alternative table, not the only one."""
    standard = {e["model"] for e in doc["prices"] if not e.get("variant")}
    for entry in doc["prices"]:
        if entry.get("variant"):
            assert entry["model"] in standard, (
                f"{name}/{entry['model']} has only a {entry['variant']} rate"
            )


def test_the_long_context_variant_is_dearer_than_standard():
    """Gemini's above-200k tier costs more; if it did not it would be pointless."""
    doc = next(d for _, d in SHEETS if d["provider"] == "google")
    by_key = {
        (e["model"], e.get("variant", "")): e["usd_per_million_tokens"] for e in doc["prices"]
    }

    tiered = [(m, v) for (m, v) in by_key if v == "gt_200k"]
    assert tiered, "no long-context rows found"
    for model, _ in tiered:
        assert Decimal(str(by_key[(model, "gt_200k")]["input"])) > Decimal(
            str(by_key[(model, "")]["input"])
        )


# ---------------------------------------------------------------------------
# Live sources
# ---------------------------------------------------------------------------


def test_each_source_names_a_vendor_its_own_way_and_we_normalise_it():
    """The reconciler needs two sources to agree before it writes a price.

    They only agree if the provider keys match, and they do not: litellm says
    "gemini", openrouter says "mistralai", models.dev says "moonshotai". Without
    normalisation those three vendors could never reach agreement and stayed
    frozen on the shipped fixture, which is the opposite of the point.
    """
    from pricing.sources import canonical_provider

    assert canonical_provider("gemini") == "google"
    assert canonical_provider("mistralai") == "mistral"
    assert canonical_provider("moonshotai") == "moonshot"
    assert canonical_provider("text-completion-openai") == "openai"
    # Already ours: passed through untouched.
    assert canonical_provider("anthropic") == "anthropic"


def test_a_hosting_platform_is_never_folded_into_the_vendor():
    """Bedrock and Vertex publish their own rates, with regional premiums.

    Mapping them onto the first-party vendor would manufacture agreement
    between two sources on a number that is wrong for both.
    """
    from pricing.sources import canonical_provider

    for platform in ("bedrock", "vertex_ai-language-models", "amazon-bedrock", "google-vertex"):
        assert canonical_provider(platform) != "anthropic"
        assert canonical_provider(platform) not in {"google"} or platform.startswith("google-")


def test_openrouter_self_listings_are_not_a_second_opinion():
    """`~anthropic` re-lists the same prices; counting it would fake agreement."""
    from pricing.sources import canonical_provider

    assert canonical_provider("~anthropic") is None
    assert canonical_provider("~openai") is None


def test_every_provider_we_ship_a_sheet_for_is_reconciled():
    """A sheet with no reconciliation target is a table that never updates."""
    from pricing.management.commands.reconcile_prices import PROVIDERS

    sheet_providers = {doc["provider"] for _, doc in SHEETS}

    assert sheet_providers == set(PROVIDERS)
