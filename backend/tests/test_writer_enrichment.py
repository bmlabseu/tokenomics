"""The writer must fill the derived columns, or every cost panel reads zero."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from otlp import enrich
from pricing.lookup import cost_micros as pricing_cost_micros
from pricing.models import TokenType


def _event(**attrs):
    return {
        "tenant_id": "1",
        "ts_nano": 1_786_966_349_000_000_000,
        "event_name": "claude_code.api_request",
        "attributes": {
            "model": "claude-opus-4-5-20250929",
            "input_tokens": "1000",
            "output_tokens": "500",
            "cache_read_tokens": "10000",
            "cache_creation_tokens": "200",
            "user.email": "dev@acme.example",
            "app.version": "2.1.0",
            **attrs,
        },
        "resource": {"team.id": "platform"},
    }


def test_tool_derived_from_event_name():
    assert enrich.tool_of("claude_code.api_request") == "claude_code"
    assert enrich.tool_of("codex.api_request") == "codex"
    # An unknown tool must be labelled, not silently attributed to Claude Code.
    assert enrich.tool_of("something_else.api_request") == "unknown"


def test_token_counts_parse_and_default():
    counts = enrich.token_counts(_event()["attributes"])
    assert counts["input"] == 1000
    assert counts["output"] == 500
    assert counts["cache_read"] == 10000
    assert counts["cache_creation"] == 200
    # Claude Code emits no reasoning tokens; Codex and Gemini do.
    assert counts["reasoning"] == 0


def test_reasoning_tokens_read_when_present():
    counts = enrich.token_counts({"reasoning_tokens": "42"})
    assert counts["reasoning"] == 42


def test_unparseable_token_count_is_zero_not_a_crash():
    assert enrich.token_counts({"input_tokens": "not-a-number"})["input"] == 0


def test_non_dict_attributes_degrade_to_empty_not_crash():
    """A hostile JSON body can put a scalar where a map belongs."""
    row = _event()
    row["attributes"] = "not-a-map"
    enriched = enrich.enrich_event(row)
    assert enriched["tool"] == "claude_code"
    assert enriched["developer_id"] == ""
    # The record still lands with a labelled bucket, not a broken insert.
    assert enriched["cost_usd_derived_micros"] == 0


def test_unknown_speed_is_not_priced_as_standard(caplog):
    """A vendor renaming 'normal' must not silently select the standard rate.

    The standard rate is the fallback, but the rename has to be visible: a first
    occurrence is logged so the price book can be corrected rather than quietly
    understating premium traffic forever.
    """
    with caplog.at_level("WARNING", logger="otlp.enrich"):
        value = enrich._speed({"speed": "premium"})
    assert value == ""
    assert any("premium" in record.message for record in caplog.records)


def test_normal_speed_is_the_silent_default(caplog):
    with caplog.at_level("WARNING", logger="otlp.enrich"):
        assert enrich._speed({"speed": "normal"}) == ""
        assert enrich._speed({}) == ""
    assert not any("normal" in record.message for record in caplog.records)


@pytest.mark.django_db
def test_cost_is_non_zero_for_a_priced_model(seeded_prices):
    row = enrich.enrich_event(_event())
    assert row["cost_usd_derived_micros"] > 0, (
        "Derived cost is zero. Prices live in Postgres so no materialised view "
        "can compute this; if the writer does not fill it, every cost panel reads zero."
    )
    # _event()'s default attributes carry a non-zero cache_creation_tokens
    # count -- Claude Code's cache-write count has no 5-minute/1-hour split, so
    # a cost derived from it is a floor even though every token type priced.
    # See TestCostBasis below for the fully-'complete' case.
    assert row["cost_basis"] == "floor"
    assert row["tool"] == "claude_code"
    assert row["tool_version"] == "2.1.0"


@pytest.mark.django_db
def test_unpriced_model_yields_zero_and_flags_incomplete(seeded_prices):
    row = enrich.enrich_event(_event(model="some-model-we-have-never-seen"))
    assert row["cost_usd_derived_micros"] == 0
    # Unpriced must be distinguishable from genuinely free -- both are 0.
    assert row["cost_basis"] == "unpriced"


@pytest.mark.django_db
def test_non_billed_events_are_not_priced(seeded_prices):
    row = _event()
    row["event_name"] = "claude_code.tool_result"
    enriched = enrich.enrich_event(row)
    assert enriched["cost_usd_derived_micros"] == 0
    # Not a billed request at all -- cost_basis has nothing to claim, and must
    # not be confused with the pre-migration '' or with a real free result.
    assert enriched["cost_basis"] == ""


@pytest.mark.django_db
def test_pricing_failure_does_not_stall_ingestion(monkeypatch, seeded_prices):
    def boom(*args, **kwargs):
        raise RuntimeError("pricing backend down")

    monkeypatch.setattr("pricing.lookup.cost_micros", boom)
    row = enrich.enrich_event(_event())
    assert row["cost_usd_derived_micros"] == 0
    assert row["cost_basis"] == "unpriced"


@pytest.mark.django_db
def test_unresolved_identity_still_produces_a_row():
    """Telemetry from an unknown developer counts in org totals, unassigned."""
    row = enrich.enrich_event(_event(**{"user.email": "stranger@nowhere.example"}))
    assert row["developer_id"] == ""
    assert row["tool"] == "claude_code"


@pytest.mark.django_db
def test_developer_id_resolves_from_email(make_tenant):
    from tenants.models import Developer, DeveloperIdentity

    tenant = make_tenant("acme")
    # A prior unresolved lookup caches the miss, which is exactly what
    # invalidate_developer exists to clear when resolution later links them.
    enrich.invalidate_developer(str(tenant.pk), "dev@acme.example")
    developer = Developer.objects.create(tenant=tenant, display_name="Dev")
    DeveloperIdentity.objects.create(
        tenant=tenant,
        developer=developer,
        kind=DeveloperIdentity.Kind.ANTHROPIC_EMAIL,
        value="dev@acme.example",
        confirmed=True,
    )

    row = _event()
    row["tenant_id"] = str(tenant.pk)
    assert enrich.enrich_event(row)["developer_id"] == str(developer.pk)


@pytest.mark.django_db
def test_writer_column_list_matches_the_row_builder():
    """A column added to one and not the other misaligns every insert."""
    from otlp.management.commands.otlp_writer import EVENT_COLUMNS, Command

    assert len(Command._event_row(_event())) == len(EVENT_COLUMNS)


@pytest.mark.django_db
def test_provider_attribute_wins_over_tool_default(seeded_prices):
    """codex's tool default is openai, but the event says anthropic and the
    seeded price book only has an anthropic row for this model -- proof the
    attribute, not the tool's default, selects which price book is read.
    """
    row = _event(provider="anthropic")
    row["event_name"] = "codex.api_request"
    enriched = enrich.enrich_event(row)
    assert enriched["tool"] == "codex"
    assert enriched["cost_usd_derived_micros"] > 0
    assert enriched["cost_basis"] == "floor"


@pytest.mark.django_db
def test_deepseek_official_alias_prices_from_the_deepseek_book(seeded_deepseek_prices):
    row = _event(model="deepseek-v4-flash-20250601", provider="deepseek-official")
    row["event_name"] = "dsh.api_request"
    enriched = enrich.enrich_event(row)
    assert enriched["tool"] == "dsh"
    assert enriched["cost_usd_derived_micros"] > 0
    assert enriched["cost_basis"] == "floor"


@pytest.mark.django_db
def test_reasoning_billed_in_output_keeps_cost_complete(seeded_deepseek_prices):
    """DeepSeek's price sheet has no reasoning row: pricing reasoning tokens
    separately would mark an otherwise fully priced row incomplete for a
    token type that was never billed on its own.

    cache_creation_tokens is zeroed here deliberately: this test isolates the
    reasoning-exclusion behaviour, and _event()'s default non-zero
    cache_creation count would otherwise make every case here 'floor' for an
    unrelated reason, masking whether the reasoning exclusion worked at all.
    """
    row = _event(
        model="deepseek-v4-flash-20250601",
        provider="deepseek-official",
        reasoning_tokens="300",
        reasoning_billed_in_output="true",
        cache_creation_tokens="0",
    )
    row["event_name"] = "dsh.api_request"
    enriched = enrich.enrich_event(row)
    assert enriched["cost_basis"] == "complete"
    assert enriched["tokens_reasoning"] == 300


class TestCostBasis:
    """`cost_basis` (clickhouse/migrations/0028): the persisted replacement for
    the `cost_complete`/`cost_is_floor` flags that used to be computed and then
    thrown away before the writer's column list, leaving a price-book gap
    indistinguishable from a genuinely free model."""

    @pytest.mark.django_db
    def test_a_fully_priced_request_with_no_duration_blind_tokens_is_complete(self, seeded_prices):
        row = enrich.enrich_event(_event(cache_creation_tokens="0"))
        assert row["cost_usd_derived_micros"] > 0
        assert row["cost_basis"] == "complete"

    @pytest.mark.django_db
    def test_an_estimated_token_count_outranks_a_complete_price_lookup(self, seeded_prices):
        """Feature 5's local readers set this when counts are a char-count
        guess. Even a request that would otherwise be 'complete' is only ever
        as good as the token count it was priced against."""
        row = enrich.enrich_event(
            _event(cache_creation_tokens="0", **{"tokenomics.tokens_estimated": "true"})
        )
        assert row["cost_basis"] == "estimated"

    @pytest.mark.django_db
    def test_an_estimated_flag_outranks_an_unpriced_model_too(self):
        """No price and an estimated count: 'estimated' still wins the report,
        because that is the more actionable fact -- a customer can fix an
        unpriced model, but not a token count nothing ever measured exactly."""
        row = enrich.enrich_event(
            _event(model="some-model-we-have-never-seen", **{"tokenomics.tokens_estimated": "true"})
        )
        assert row["cost_basis"] == "estimated"

    @pytest.mark.django_db
    def test_a_non_billed_event_never_reports_a_cost_basis_at_all(self):
        row = _event()
        row["event_name"] = "claude_code.tool_decision"
        assert enrich.enrich_event(row)["cost_basis"] == ""

    @pytest.mark.django_db
    def test_the_metric_path_agrees_with_the_event_path(self, seeded_prices):
        """Both paths must land on the same vocabulary for the same shape of
        request, or the same real spend would read differently depending on
        which one the CLI version happened to emit."""
        row = {
            "tenant_id": "1",
            "ts_nano": 1_786_966_349_000_000_000,
            "metric_name": "claude_code.token.usage",
            "value": 200.0,
            "is_delta": True,
            "attributes": {"model": "claude-opus-4-5-20250929", "type": "cacheCreation"},
            "resource": {},
        }
        enriched = enrich.enrich_metric(row)
        assert enriched["cost_usd_derived_micros"] > 0
        assert enriched["cost_basis"] == "floor"


class TestCacheCreation1h:
    """`cache_creation_1h_tokens` is a breakout of how much of the vendor's
    undifferentiated `cache_creation_tokens` total was billed at the 1-hour
    rate, not a second additive count -- see TOKEN_ATTRIBUTES and
    `enrich_event`'s `pricing_tokens` split."""

    @pytest.mark.django_db
    def test_ephemeral_1h_attribute_is_priced_at_the_1h_rate(self, seeded_cache_1h_prices):
        # 500 total cache-write tokens, 300 of them 1-hour: pricing must split
        # 200 at the 5-minute rate and 300 at the 1-hour rate, not price all
        # 500 at the 5-minute rate (understating) or all 500 at both rates
        # (double-counting).
        row = enrich.enrich_event(
            _event(cache_creation_tokens="500", cache_creation_1h_tokens="300")
        )
        expected = (
            seeded_cache_1h_prices[TokenType.INPUT] * 1_000
            + seeded_cache_1h_prices[TokenType.OUTPUT] * 500
            + seeded_cache_1h_prices[TokenType.CACHE_READ] * 10_000
            + seeded_cache_1h_prices[TokenType.CACHE_CREATION] * 200
            + seeded_cache_1h_prices[TokenType.CACHE_CREATION_1H] * 300
        ) // 1_000_000
        assert row["cost_usd_derived_micros"] == expected

    @pytest.mark.django_db
    def test_missing_1h_price_row_degrades_to_floor_not_the_5m_rate(self, seeded_prices):
        """`seeded_prices` has no CACHE_CREATION_1H row. A request that
        reports a 1h breakout must not be silently priced as if it were all
        5-minute -- the 1h tokens must show up as missing and the basis must
        say so, even though the rest of the request priced fine."""
        row = enrich.enrich_event(
            _event(cache_creation_tokens="500", cache_creation_1h_tokens="300")
        )
        assert row["cost_usd_derived_micros"] > 0
        assert row["cost_basis"] == "floor"
        # The 5-minute remainder (200) still priced; only the 1h portion (300)
        # is unpriced. If the 1h rate had silently been substituted with the
        # 5-minute one, this total would be higher than the price book
        # actually supports.
        no_1h_cost, _ = pricing_cost_micros(
            "anthropic",
            "claude-opus-4-5-20250929",
            {"cache_creation": 200},
            date(2026, 8, 17),
        )
        assert row["cost_usd_derived_micros"] >= no_1h_cost

    @pytest.mark.django_db
    def test_cache_creation_tokens_attribute_stays_the_sum(self, seeded_cache_1h_prices):
        """The persisted `cache_creation_tokens` attribute -- and therefore
        ClickHouse's derived column of the same name -- must remain the full
        5m+1h total. Only the cost derivation sees the split; there is no new
        column and nothing here may rewrite the stored count down to the 5m
        remainder."""
        row = enrich.enrich_event(
            _event(cache_creation_tokens="500", cache_creation_1h_tokens="300")
        )
        assert row["attributes"]["cache_creation_tokens"] == "500"
        assert row["attributes"]["cache_creation_1h_tokens"] == "300"


class TestPromptTierSelection:
    """Gemini's `gt_200k` variant is a whole-rate-card swap once a prompt
    crosses PROMPT_TIER_THRESHOLD tokens -- selecting it is enrich.py's job;
    `pricing.lookup` only stores and matches the row."""

    @pytest.mark.django_db
    def test_a_big_prompt_is_priced_at_the_gt_200k_rate(self, seeded_google_prices):
        row = _event(
            model="gemini-3.1-pro",
            input_tokens="250000",
            output_tokens="1000",
            cache_read_tokens="0",
            cache_creation_tokens="0",
        )
        row["event_name"] = "gemini_cli.api_request"
        row = enrich.enrich_event(row)
        standard_cost = (
            250_000 * seeded_google_prices["standard_input"]
            + 1_000 * seeded_google_prices["standard_output"]
        ) // 1_000_000
        assert row["cost_usd_derived_micros"] > standard_cost
        expected = (
            250_000 * seeded_google_prices["gt_200k_input"]
            + 1_000 * seeded_google_prices["gt_200k_output"]
        ) // 1_000_000
        assert row["cost_usd_derived_micros"] == expected

    @pytest.mark.django_db
    def test_a_small_prompt_is_priced_at_the_standard_rate(self, seeded_google_prices):
        row = _event(
            model="gemini-3.1-pro",
            input_tokens="1000",
            output_tokens="500",
            cache_read_tokens="0",
            cache_creation_tokens="0",
        )
        row["event_name"] = "gemini_cli.api_request"
        row = enrich.enrich_event(row)
        expected = (
            1_000 * seeded_google_prices["standard_input"]
            + 500 * seeded_google_prices["standard_output"]
        ) // 1_000_000
        assert row["cost_usd_derived_micros"] == expected

    @pytest.mark.django_db
    def test_a_model_with_no_gt_200k_row_is_unaffected(self, seeded_google_prices):
        """A big prompt on a model that never published a long-context tier
        must fall back to the standard rate, not stay unpriced."""
        row = _event(
            model="gemini-2.5-flash-lite",
            input_tokens="250000",
            output_tokens="500",
            cache_read_tokens="0",
            cache_creation_tokens="0",
        )
        row["event_name"] = "gemini_cli.api_request"
        row = enrich.enrich_event(row)
        expected = (
            250_000 * seeded_google_prices["flash_input"]
            + 500 * seeded_google_prices["flash_output"]
        ) // 1_000_000
        assert row["cost_usd_derived_micros"] == expected
        assert row["cost_basis"] == "complete"


@pytest.fixture
def seeded_google_prices(db):
    from pricing.lookup import invalidate
    from pricing.models import ModelPrice, TokenType

    rates = {
        "standard_input": 2_000_000,
        "standard_output": 12_000_000,
        "gt_200k_input": 4_000_000,
        "gt_200k_output": 18_000_000,
        "flash_input": 300_000,
        "flash_output": 2_500_000,
    }
    common = {"provider": "google", "valid_from": date(2025, 1, 1), "source": "test"}
    ModelPrice.objects.create(
        model="gemini-3.1-pro*",
        token_type=TokenType.INPUT,
        usd_micros_per_million_tokens=rates["standard_input"],
        **common,
    )
    ModelPrice.objects.create(
        model="gemini-3.1-pro*",
        token_type=TokenType.OUTPUT,
        usd_micros_per_million_tokens=rates["standard_output"],
        **common,
    )
    ModelPrice.objects.create(
        model="gemini-3.1-pro*",
        token_type=TokenType.INPUT,
        variant="gt_200k",
        usd_micros_per_million_tokens=rates["gt_200k_input"],
        **common,
    )
    ModelPrice.objects.create(
        model="gemini-3.1-pro*",
        token_type=TokenType.OUTPUT,
        variant="gt_200k",
        usd_micros_per_million_tokens=rates["gt_200k_output"],
        **common,
    )
    # Deliberately no gt_200k row: this family never publishes one.
    ModelPrice.objects.create(
        model="gemini-2.5-flash-lite*",
        token_type=TokenType.INPUT,
        usd_micros_per_million_tokens=rates["flash_input"],
        **common,
    )
    ModelPrice.objects.create(
        model="gemini-2.5-flash-lite*",
        token_type=TokenType.OUTPUT,
        usd_micros_per_million_tokens=rates["flash_output"],
        **common,
    )
    invalidate()
    return rates


@pytest.fixture
def seeded_cache_1h_prices(db):
    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 15_000_000,
        TokenType.OUTPUT: 75_000_000,
        TokenType.CACHE_READ: 1_500_000,
        TokenType.CACHE_CREATION: 18_750_000,
        TokenType.CACHE_CREATION_1H: 30_000_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider="anthropic",
            model="claude-opus-4-5*",
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    from pricing.lookup import invalidate

    invalidate()
    return rates


@pytest.fixture
def seeded_deepseek_prices(db):
    from pricing.models import ModelPrice, TokenType

    # Deliberately no REASONING row: the real deepseek price sheet does not
    # publish one, which is exactly the case the billed-in-output test above
    # depends on.
    rates = {
        TokenType.INPUT: 300_000,
        TokenType.OUTPUT: 1_200_000,
        TokenType.CACHE_READ: 30_000,
        TokenType.CACHE_CREATION: 375_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider="deepseek",
            model="deepseek-v4-flash*",
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )

    from pricing.lookup import invalidate

    invalidate()
    return rates


@pytest.fixture
def seeded_prices(db):
    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 15_000_000,
        TokenType.OUTPUT: 75_000_000,
        TokenType.CACHE_READ: 1_500_000,
        TokenType.CACHE_CREATION: 18_750_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider="anthropic",
            model="claude-opus-4-5*",
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    from pricing.lookup import invalidate

    invalidate()
    return rates


# ---------------------------------------------------------------------------
# Against a real ClickHouse: cost_basis through both materialised views.
# ---------------------------------------------------------------------------
#
# The Python-level tests above prove `enrich_*` computes the right value; they
# say nothing about whether `mv_api_request` and `mv_metric_fact`
# (clickhouse/migrations/0028) actually carry the column from `event_raw` and
# `metric_raw` into `fact_api_request` -- a materialised view's column list is
# checked only by the server, at CREATE time, against real SQL. Reusing the
# `ch`/`ch_conn`/`ch_server`/`tenant` harness (test_analytics_clickhouse.py)
# rather than mocking is the same call every clickhouse-marked test in this
# suite makes: mocking would give false confidence about exactly the thing
# being tested here.

from tests import test_analytics_clickhouse as _ch_harness  # noqa: E402

ch_conn = _ch_harness.ch_conn
ch_server = _ch_harness.ch_server
ch = _ch_harness.ch
tenant = _ch_harness.tenant

_CH_EVENT_COLUMNS = [
    "tenant_id",
    "ts",
    "event_name",
    "session_id",
    "user_email",
    "cost_usd_derived_micros",
    "cost_basis",
    "attributes",
]
_CH_METRIC_COLUMNS = [
    "tenant_id",
    "ts",
    "metric_name",
    "value",
    "is_delta",
    "session_id",
    "user_email",
    "model",
    "token_type",
    "tokens",
    "cost_usd_derived_micros",
    "cost_basis",
]


@pytest.mark.clickhouse
def test_cost_basis_lands_in_fact_api_request_via_the_event_path(ch, tenant):
    ch.insert(
        "event_raw",
        [
            [
                tenant,
                datetime.now(),
                "claude_code.api_request",
                "sess-event",
                "dev@example.test",
                5_000,
                "floor",
                {"model": "claude-opus-5"},
            ]
        ],
        _CH_EVENT_COLUMNS,
    )

    rows = ch.rows(
        f"SELECT cost_basis, cost_usd_derived_micros FROM {ch.database}.fact_api_request FINAL "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND session_id = 'sess-event'",
        tenant_id=tenant,
    )

    assert rows == [{"cost_basis": "floor", "cost_usd_derived_micros": 5_000}]


@pytest.mark.clickhouse
def test_cost_basis_lands_in_fact_api_request_via_the_metric_path(ch, tenant):
    ch.insert(
        "metric_raw",
        [
            [
                tenant,
                datetime.now(),
                "claude_code.token.usage",
                200.0,
                True,
                "sess-metric",
                "dev@example.test",
                "claude-opus-5",
                "cache_creation",
                200,
                7_000,
                "floor",
            ]
        ],
        _CH_METRIC_COLUMNS,
    )

    rows = ch.rows(
        f"SELECT cost_basis, cost_usd_derived_micros FROM {ch.database}.fact_api_request FINAL "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND session_id = 'sess-metric'",
        tenant_id=tenant,
    )

    assert rows == [{"cost_basis": "floor", "cost_usd_derived_micros": 7_000}]
