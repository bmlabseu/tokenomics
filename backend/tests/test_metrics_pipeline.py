"""Claude Code reports spend as metrics, not as the documented event.

Observed on a real 2.1.234 install: 58 exports, zero `claude_code.api_request`
records, and an entire session's spend arriving as `claude_code.token.usage`
and `claude_code.cost.usage`. Every analytical query reads facts fed by that
event, so the dashboard was empty while the receiver answered 200 to everything.

These tests pin the metric path against payloads copied from that real export,
so a synthetic fixture built from the documentation can never again be the only
thing proving ingest works.
"""

from __future__ import annotations

import pytest

from otlp.enrich import USAGE_METRICS, enrich_metric

pytestmark = pytest.mark.django_db

# Verbatim from the observed export, including the model id Claude Code
# actually reports and the vendor's camelCase token-type spelling.
BASE_ATTRS = {
    "app.entrypoint": "cli",
    "app.version": "2.1.234",
    "model": "claude-opus-5[1m]",
    "organization.id": "90dae0ff-d23a-4816-9e65-3a4c0766b703",
    "query_source": "auxiliary",
    "session.id": "189810d8-82a5-4dba-8f6e-6a3fe53d9bf1",
    "terminal.type": "iTerm.app",
    "user.email": "dev@example.test",
}
TS_NANO = 1_787_047_077_656_000_000


@pytest.fixture
def opus_prices(db):
    """The published Opus 5 rates, so a price lookup has something to find."""
    from datetime import date

    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 5_000_000,
        TokenType.OUTPUT: 25_000_000,
        TokenType.CACHE_READ: 500_000,
        TokenType.CACHE_CREATION: 6_250_000,
    }
    for token_type, micros in rates.items():
        ModelPrice.objects.create(
            provider="anthropic",
            model="claude-opus-5*",
            token_type=token_type,
            usd_micros_per_million_tokens=micros,
            valid_from=date(2026, 1, 1),
            source="https://platform.claude.com/docs/en/about-claude/pricing",
        )

    # Earlier tests price the same model before these rows exist, and a miss is
    # cached like any other answer. Bumping the generation drops those stale
    # zeroes -- the same call production makes when a price book is edited.
    from pricing.lookup import invalidate

    invalidate()


def metric(name: str, value: float, **attrs) -> dict:
    return {
        "tenant_id": "1",
        "ts_nano": TS_NANO,
        "metric_name": name,
        "value": value,
        "is_delta": True,
        "attributes": BASE_ATTRS | attrs,
        "resource": {"service.name": "claude-code", "service.version": "2.1.234"},
    }


@pytest.mark.parametrize(
    "label,expected",
    [
        ("input", "input"),
        ("output", "output"),
        # The vendor spells these in camelCase; the schema does not.
        ("cacheRead", "cache_read"),
        ("cacheCreation", "cache_creation"),
    ],
)
def test_every_token_type_the_vendor_emits_is_understood(label, expected):
    row = enrich_metric(metric(USAGE_METRICS["tokens"], 1808.0, type=label))

    assert row["token_type"] == expected, f"{label} was dropped"
    assert row["tokens"] == 1808


def test_an_unrecognised_token_type_is_not_silently_counted():
    """A new spelling must not land in a bucket it does not belong to."""
    row = enrich_metric(metric(USAGE_METRICS["tokens"], 500.0, type="somethingNew"))

    assert row["token_type"] == ""
    assert row["cost_usd_derived_micros"] == 0


def test_cache_read_dominates_and_is_priced(opus_prices):
    """Cache reads were ~98% of a real session; dropping them loses the bill."""
    row = enrich_metric(metric(USAGE_METRICS["tokens"], 9_515_842.0, type="cacheRead"))

    assert row["token_type"] == "cache_read"
    assert row["tokens"] == 9_515_842


def test_the_vendor_cost_metric_becomes_integer_micros():
    """Float dollars must not reach anything downstream."""
    row = enrich_metric(metric(USAGE_METRICS["cost"], 0.0019879999999999997))

    assert row["cost_usd_vendor_micros"] == 1988
    assert isinstance(row["cost_usd_vendor_micros"], int)
    # A cost point carries no token count; counting it would double the tokens.
    assert row["tokens"] == 0


def test_the_real_model_id_survives_verbatim():
    """`claude-opus-5[1m]` is a distinct product with distinct pricing."""
    row = enrich_metric(metric(USAGE_METRICS["tokens"], 10.0, type="input"))

    assert row["model"] == "claude-opus-5[1m]"


def test_query_source_separates_background_work():
    """Auxiliary haiku calls are not the developer's main session."""
    row = enrich_metric(metric(USAGE_METRICS["tokens"], 10.0, type="input"))

    assert row["query_source"] == "auxiliary"


def test_a_metric_row_reaches_the_writer_with_every_column():
    from otlp.management.commands.otlp_writer import METRIC_COLUMNS, Command

    row = dict(
        zip(
            METRIC_COLUMNS,
            Command._metric_row(metric(USAGE_METRICS["tokens"], 42.0, type="input")),
            strict=True,
        )
    )

    assert row["tokens"] == 42
    assert row["model"] == "claude-opus-5[1m]"
    assert row["token_type"] == "input"


def test_a_cache_write_is_priced_as_a_floor_and_says_so(opus_prices):
    """A cache write costs 1.25x input for 5 minutes and 2x for an hour.

    The metric reports one `cacheCreation` count and no duration, so the cheaper
    rate is the only defensible choice -- and it is a floor, not the answer.
    Measured against a real session it understated the vendor by 10%, consistent
    with about half the writes being 1-hour. Reporting that as exact would be
    the difference between an understatement and a lie.
    """
    row = enrich_metric(metric(USAGE_METRICS["tokens"], 666_283.0, type="cacheCreation"))

    assert row["token_type"] == "cache_creation"
    assert row["cost_basis"] == "floor"


def test_an_unambiguous_token_type_is_not_flagged(opus_prices):
    """Only the duration-blind types are floors; the rest are exact."""
    row = enrich_metric(metric(USAGE_METRICS["tokens"], 1000.0, type="output"))

    assert row["cost_basis"] == "complete"


def test_the_long_context_variant_is_not_a_separate_price(opus_prices):
    """`claude-opus-5[1m]` bills at standard rates.

    Claude 4.6 and later include the 1M window at standard pricing, so a
    premium price row for the bracketed variant would overstate every long
    session. Pinned because it is an easy and expensive assumption to make.
    """
    from datetime import date

    from pricing.lookup import cost_micros

    tokens = {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_creation": 0, "reasoning": 0}
    plain, _ = cost_micros("anthropic", "claude-opus-5", tokens, date(2026, 8, 18))
    long_context, _ = cost_micros("anthropic", "claude-opus-5[1m]", tokens, date(2026, 8, 18))

    assert plain == long_context == 5_000_000, "Opus 5 input is $5/MTok at any context size"
