"""The FOCUS view, against a real ClickHouse.

Mocking it would assert only that our Python agrees with itself. What matters
here is that the shipped migration produces every column in the contract, with
the datatype the spec declares, and that BilledCost is the derived figure.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal

import clickhouse_connect
import pytest
from focus import columns, queries

from analytics import guard
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

# Same throwaway database and migration run as the attribution suite.
ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant

T0 = datetime(2026, 5, 12, 9, 0)
DAY = T0.date()
REPO = "github.com/acme/app"
SHA = "9c1b7f2ad4e6"
PR = 4242

DERIVED_MICROS = 12_345_678
VENDOR_MICROS = 11_000_000
INPUT, OUTPUT, CACHE_READ, CACHE_CREATION, REASONING = 1000, 200, 50, 25, 30
TOKENS_TOTAL = INPUT + OUTPUT + CACHE_READ + CACHE_CREATION + REASONING

EVENT_COLUMNS = [
    "tenant_id",
    "ts",
    "event_name",
    "session_id",
    "user_email",
    "developer_id",
    "team_id",
    "tool",
    "tokens_reasoning",
    "cost_usd_derived_micros",
    "attributes",
]
INTERVAL_COLUMNS = [
    "tenant_id",
    "session_id",
    "seq",
    "repo_key",
    "branch",
    "head_sha",
    "valid_from",
    "valid_to",
]


@pytest.fixture
def guarded(ch, ch_conn, monkeypatch):
    """Point the guard's one read client at the throwaway database.

    Reaching for a fresh client instead would test a connection the application
    never uses.
    """
    client = clickhouse_connect.get_client(**ch_conn, database=ch.database)
    monkeypatch.setattr(guard, "_client", client)
    return client


@pytest.fixture
def seeded(ch, tenant, guarded):
    """One attributed request, matched to a PR by commit sha."""
    ch.insert(
        "session_interval",
        [
            [
                tenant,
                "s1",
                0,
                REPO,
                "feature/a",
                SHA,
                T0 - timedelta(hours=1),
                T0 + timedelta(hours=1),
            ]
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [
            [
                tenant,
                "s1",
                PR,
                REPO,
                "commit_sha",
                1.0,
                T0 - timedelta(hours=1),
                T0 + timedelta(hours=1),
            ]
        ],
        harness.LINK_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            [
                tenant,
                T0,
                "claude_code.api_request",
                "s1",
                "dev@example.test",
                "dev-1",
                "platform",
                "claude_code",
                REASONING,
                DERIVED_MICROS,
                {
                    "model": "claude-sonnet-4-5",
                    "input_tokens": str(INPUT),
                    "output_tokens": str(OUTPUT),
                    "cache_read_tokens": str(CACHE_READ),
                    "cache_creation_tokens": str(CACHE_CREATION),
                    "cost_usd_micros": str(VENDOR_MICROS),
                },
            ]
        ],
        EVENT_COLUMNS,
    )
    return tenant


def window(tenant_id: str, virtual_currency: bool = False) -> queries.Window:
    return queries.Window(
        tenant_id=tenant_id, start=DAY, end=DAY, virtual_currency=virtual_currency
    )


def one_row(tenant_id: str, virtual_currency: bool = False) -> dict:
    rows = queries.FocusQuery(tenant_id).page(
        window(tenant_id, virtual_currency), limit=10, offset=0
    )
    assert len(rows) == 1
    return rows[0]


def test_the_row_carries_every_column_in_the_contract(seeded):
    assert set(one_row(seeded)) == set(columns.NAMES)


def test_no_mandatory_column_comes_back_null(seeded):
    row = one_row(seeded)
    nulls = [
        name
        for name in columns.MANDATORY_COLUMNS
        if row[name] is None and not columns.BY_NAME[name].nullable
    ]
    assert nulls == []


def test_every_column_arrives_with_the_datatype_the_schema_declares(seeded):
    row = one_row(seeded)
    checks = {
        columns.DECIMAL: lambda value: isinstance(value, Decimal),
        columns.INTEGER: lambda value: isinstance(value, int) and not isinstance(value, bool),
        columns.BOOLEAN: lambda value: isinstance(value, bool),
        columns.STRING: lambda value: isinstance(value, str),
        columns.JSON: lambda value: isinstance(json.loads(value), dict),
        # Spelled in strftime deliberately: DATETIME_FORMAT is a ClickHouse
        # pattern, so reusing it here would agree with the same mistake.
        columns.DATETIME: lambda value: datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ"),
    }

    for column in columns.COLUMNS:
        value = row[column.name]
        if value is None:
            assert column.nullable, f"{column.name} is null but declared non-nullable"
            continue
        assert checks[column.datatype](value), f"{column.name} is {type(value).__name__}"


def test_billed_cost_is_the_derived_figure_not_the_vendors(seeded):
    row = one_row(seeded)

    assert row["BilledCost"] == Decimal(DERIVED_MICROS) / Decimal(1_000_000)
    # All four cost columns are the same number; none of them is the vendor's.
    assert row["EffectiveCost"] == row["ContractedCost"] == row["ListCost"] == row["BilledCost"]
    assert row["x_TokenomicsVendorReportedCost"] == Decimal(VENDOR_MICROS) / Decimal(1_000_000)
    assert row["x_TokenomicsVendorReportedCost"] != row["BilledCost"]
    assert row["x_TokenomicsCostIsCalculated"] is True


def test_the_quantity_is_every_token_class_summed(seeded):
    row = one_row(seeded)

    assert row["PricingQuantity"] == Decimal(TOKENS_TOTAL)
    assert row["ConsumedQuantity"] == Decimal(TOKENS_TOTAL)
    assert (row["PricingUnit"], row["ConsumedUnit"]) == ("Tokens", "Tokens")
    assert row["x_TokenomicsInputTokens"] == INPUT
    assert row["x_TokenomicsOutputTokens"] == OUTPUT
    assert row["x_TokenomicsCacheReadTokens"] == CACHE_READ
    assert row["x_TokenomicsCacheCreationTokens"] == CACHE_CREATION
    assert row["x_TokenomicsReasoningTokens"] == REASONING
    assert row["x_TokenomicsRequestCount"] == 1


def test_the_custom_columns_carry_the_attribution(seeded):
    """The differentiator: FOCUS has no concept of a pull request."""
    row = one_row(seeded)

    assert row["x_TokenomicsPullRequest"] == PR
    assert row["x_TokenomicsCommitSha"] == SHA
    assert row["x_TokenomicsAttributionMethod"] == "commit_sha"
    assert row["x_TokenomicsAttributionConfidence"] == Decimal("1.0000")
    assert row["x_TokenomicsSubjectType"] == "person"
    assert row["x_TokenomicsRepository"] == REPO
    assert row["x_TokenomicsBranch"] == "feature/a"
    assert row["x_TokenomicsTool"] == "claude_code"
    assert row["x_TokenomicsCostMethod"] == "tokenomics_dated_price_table"


def test_the_spec_constrained_values_stay_inside_their_allowed_sets(seeded):
    row = one_row(seeded)

    assert row["ServiceCategory"] in columns.SERVICE_CATEGORIES
    assert row["ServiceSubcategory"] in columns.AI_SUBCATEGORIES
    assert row["ChargeCategory"] in columns.CHARGE_CATEGORIES
    assert row["ChargeFrequency"] in columns.CHARGE_FREQUENCIES
    assert row["PricingCategory"] in columns.PRICING_CATEGORIES
    # Only 'Correction' is allowed; every other charge MUST be null.
    assert row["ChargeClass"] is None


def test_the_charge_period_is_a_day_and_the_billing_period_a_month(seeded):
    row = one_row(seeded)

    assert row["ChargePeriodStart"] == "2026-05-12T00:00:00Z"
    assert row["ChargePeriodEnd"] == "2026-05-13T00:00:00Z"
    assert row["BillingPeriodStart"] == "2026-05-01T00:00:00Z"
    assert row["BillingPeriodEnd"] == "2026-06-01T00:00:00Z"


def test_the_tags_column_is_a_flat_key_value_object(seeded):
    tags = json.loads(one_row(seeded)["Tags"])

    assert tags == {"repository": REPO, "branch": "feature/a", "developer": "dev-1"}
    assert all(isinstance(value, str) for value in tags.values())


def test_the_default_pricing_currency_is_usd(seeded):
    row = one_row(seeded)

    assert row["BillingCurrency"] == "USD"
    assert row["PricingCurrency"] == "USD"
    assert row["PricingCurrencyEffectiveCost"] == row["EffectiveCost"]


def test_virtual_currency_reprices_in_tokens(seeded):
    row = one_row(seeded, virtual_currency=True)

    assert row["PricingCurrency"] == "Tokens"
    assert row["PricingCurrencyEffectiveCost"] == row["PricingQuantity"]
    assert row["PricingCurrencyListUnitPrice"] == Decimal(1)
    # A national currency whichever reading the caller asked for.
    assert row["BillingCurrency"] == "USD"


def test_a_foreign_tenant_sees_none_of_it(seeded):
    other = f"{seeded}-other"

    assert queries.FocusQuery(other).page(window(other), limit=10, offset=0) == []
    assert queries.FocusQuery(other).count(window(other)) == 0


def test_the_window_bounds_the_rows(seeded):
    before = queries.Window(
        tenant_id=seeded, start=DAY - timedelta(days=3), end=DAY - timedelta(days=1)
    )

    assert queries.FocusQuery(seeded).count(window(seeded)) == 1
    assert queries.FocusQuery(seeded).page(before, limit=10, offset=0) == []


def test_paging_walks_the_same_ordering(seeded):
    query = queries.FocusQuery(seeded)

    assert query.page(window(seeded), limit=1, offset=0)
    assert query.page(window(seeded), limit=1, offset=1) == []


def test_the_csv_header_is_the_column_contract_in_order(seeded):
    body = queries.FocusQuery(seeded).raw(window(seeded), fmt="CSVWithNames", limit=10, offset=0)

    header = body.decode().splitlines()[0].replace('"', "").split(",")
    assert header == list(columns.NAMES)


def test_parquet_comes_back_framed(seeded):
    body = queries.FocusQuery(seeded).raw(window(seeded), fmt="Parquet", limit=10, offset=0)

    # Parquet files start and end with the magic bytes; anything else means the
    # server streamed something we would have written to a .parquet key anyway.
    assert body[:4] == b"PAR1"
    assert body[-4:] == b"PAR1"
