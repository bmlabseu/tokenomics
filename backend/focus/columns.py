"""The column contract, in one place.

The ClickHouse view, the API projection, the CSV/Parquet header and the tests
all read this list, so a column cannot exist in one of them and not the others.
"""

from __future__ import annotations

from dataclasses import dataclass

FOCUS_VERSION = "1.4"
DATASET = "CostAndUsage"

# Feature levels, per the spec's overview: MUST unconditionally, MUST with
# conditions, SHOULD.
MANDATORY = "Mandatory"
CONDITIONAL = "Conditional"
RECOMMENDED = "Recommended"

# Spec datatype names, carried through to the Schema metadata in the response.
STRING = "String"
DECIMAL = "Decimal"
DATETIME = "Date/Time"
JSON = "JSON"
BOOLEAN = "Boolean"
INTEGER = "Integer"


@dataclass(frozen=True)
class Column:
    name: str
    datatype: str
    level: str
    nullable: bool

    @property
    def is_custom(self) -> bool:
        return self.name.startswith("x_")


# Conditional FOCUS columns we cannot populate are omitted rather than emitted
# as all-null: 1.4's DatasetConfiguration attribute makes a column subset
# conformant, and a column of nulls tells a consumer nothing.
_FOCUS: tuple[Column, ...] = (
    Column("BilledCost", DECIMAL, MANDATORY, False),
    Column("BillingAccountId", STRING, MANDATORY, False),
    Column("BillingAccountName", STRING, MANDATORY, True),
    Column("BillingAccountType", STRING, CONDITIONAL, False),
    Column("BillingCurrency", STRING, MANDATORY, False),
    Column("BillingPeriodEnd", DATETIME, MANDATORY, False),
    Column("BillingPeriodStart", DATETIME, MANDATORY, False),
    Column("ChargeCategory", STRING, MANDATORY, False),
    # Only 'Correction' is an allowed value; every other charge MUST be null.
    Column("ChargeClass", STRING, MANDATORY, True),
    Column("ChargeDescription", STRING, MANDATORY, True),
    Column("ChargeFrequency", STRING, RECOMMENDED, False),
    Column("ChargePeriodEnd", DATETIME, MANDATORY, False),
    Column("ChargePeriodStart", DATETIME, MANDATORY, False),
    Column("ConsumedQuantity", DECIMAL, CONDITIONAL, True),
    Column("ConsumedUnit", STRING, CONDITIONAL, True),
    Column("ContractedCost", DECIMAL, MANDATORY, False),
    Column("ContractedUnitPrice", DECIMAL, CONDITIONAL, True),
    Column("EffectiveCost", DECIMAL, MANDATORY, False),
    Column("HostProviderName", STRING, MANDATORY, True),
    Column("InvoiceIssuerName", STRING, MANDATORY, False),
    Column("ListCost", DECIMAL, MANDATORY, False),
    Column("ListUnitPrice", DECIMAL, CONDITIONAL, True),
    Column("PricingCategory", STRING, CONDITIONAL, True),
    Column("PricingCurrency", STRING, CONDITIONAL, False),
    Column("PricingCurrencyContractedUnitPrice", DECIMAL, CONDITIONAL, True),
    Column("PricingCurrencyEffectiveCost", DECIMAL, CONDITIONAL, False),
    Column("PricingCurrencyListUnitPrice", DECIMAL, CONDITIONAL, True),
    Column("PricingQuantity", DECIMAL, MANDATORY, True),
    Column("PricingUnit", STRING, MANDATORY, True),
    Column("ResourceId", STRING, CONDITIONAL, True),
    Column("ResourceName", STRING, CONDITIONAL, True),
    Column("ResourceType", STRING, CONDITIONAL, True),
    Column("ServiceCategory", STRING, MANDATORY, False),
    Column("ServiceName", STRING, MANDATORY, False),
    # 1.3 renamed ProviderName to ServiceProviderName and added HostProviderName;
    # 1.4 removed ProviderName and PublisherName outright.
    Column("ServiceProviderName", STRING, MANDATORY, False),
    Column("ServiceSubcategory", STRING, RECOMMENDED, False),
    Column("SkuId", STRING, CONDITIONAL, True),
    Column("SkuMeter", STRING, CONDITIONAL, True),
    Column("SkuPriceId", STRING, CONDITIONAL, True),
    Column("SubAccountId", STRING, CONDITIONAL, True),
    Column("SubAccountName", STRING, CONDITIONAL, True),
    Column("SubAccountType", STRING, CONDITIONAL, True),
    Column("Tags", JSON, CONDITIONAL, True),
)

_CUSTOM: tuple[Column, ...] = (
    Column("x_TokenomicsAttributionConfidence", DECIMAL, CONDITIONAL, False),
    Column("x_TokenomicsAttributionMethod", STRING, CONDITIONAL, True),
    Column("x_TokenomicsBranch", STRING, CONDITIONAL, True),
    Column("x_TokenomicsCacheCreationTokens", INTEGER, CONDITIONAL, False),
    Column("x_TokenomicsCacheReadTokens", INTEGER, CONDITIONAL, False),
    Column("x_TokenomicsCommitSha", STRING, CONDITIONAL, True),
    # FOCUS 1.4 has no general calculated-versus-observed column: AllocatedMethodId
    # covers split cost allocation only, and we emit no origin charges for an
    # allocated charge to reconcile against. So the disclosure is ours.
    Column("x_TokenomicsCostIsCalculated", BOOLEAN, CONDITIONAL, False),
    Column("x_TokenomicsCostMethod", STRING, CONDITIONAL, False),
    Column("x_TokenomicsInputTokens", INTEGER, CONDITIONAL, False),
    Column("x_TokenomicsOutputTokens", INTEGER, CONDITIONAL, False),
    Column("x_TokenomicsPullRequest", INTEGER, CONDITIONAL, True),
    Column("x_TokenomicsReasoningTokens", INTEGER, CONDITIONAL, False),
    Column("x_TokenomicsRepository", STRING, CONDITIONAL, True),
    Column("x_TokenomicsRequestCount", INTEGER, CONDITIONAL, False),
    Column("x_TokenomicsSubjectType", STRING, CONDITIONAL, False),
    Column("x_TokenomicsTool", STRING, CONDITIONAL, False),
    Column("x_TokenomicsVendorReportedCost", DECIMAL, CONDITIONAL, False),
)

# FOCUS columns alphabetically, then custom columns alphabetically.
COLUMNS: tuple[Column, ...] = tuple(sorted(_FOCUS, key=lambda c: c.name)) + tuple(
    sorted(_CUSTOM, key=lambda c: c.name)
)

NAMES: tuple[str, ...] = tuple(column.name for column in COLUMNS)
BY_NAME: dict[str, Column] = {column.name: column for column in COLUMNS}
DATETIME_COLUMNS: tuple[str, ...] = tuple(c.name for c in COLUMNS if c.datatype == DATETIME)
MANDATORY_COLUMNS: tuple[str, ...] = tuple(c.name for c in COLUMNS if c.level == MANDATORY)

# Allowed-value sets the spec constrains and we therefore must not drift from.
SERVICE_CATEGORIES = frozenset(
    {
        "AI and Machine Learning",
        "Analytics",
        "Business Applications",
        "Compute",
        "Databases",
        "Developer Tools",
        "Identity",
        "Integration",
        "Internet of Things",
        "Management and Governance",
        "Media",
        "Migration",
        "Mobile",
        "Multicloud",
        "Networking",
        "Other",
        "Security",
        "Storage",
        "Web",
    }
)
AI_SUBCATEGORIES = frozenset(
    {
        "AI Platforms",
        "Bots",
        "Generative AI",
        "Machine Learning",
        "Natural Language Processing",
        "Other (AI and Machine Learning)",
    }
)
CHARGE_CATEGORIES = frozenset({"Usage", "Purchase", "Tax", "Credit", "Adjustment"})
CHARGE_FREQUENCIES = frozenset({"One-Time", "Recurring", "Usage-Based"})
PRICING_CATEGORIES = frozenset({"Standard", "Dynamic", "Committed", "Other"})

# ISO 8601 extended, UTC, always Z-suffixed. Applied in SQL so JSON, CSV and
# Parquet cannot disagree about it.
#
# A ClickHouse formatDateTime pattern, not a strftime one: there `%i` is minutes
# and `%M` is the full month name, so the strftime spelling silently emits
# `2026-05-12T00:May:00Z`.
DATETIME_FORMAT = "%Y-%m-%dT%H:%i:%SZ"


def schema() -> list[dict]:
    """The per-column Schema metadata FOCUS requires alongside the data."""
    return [
        {"ColumnName": column.name, "DataType": column.datatype, "AllowsNulls": column.nullable}
        for column in COLUMNS
    ]


__all__ = [
    "BY_NAME",
    "COLUMNS",
    "DATASET",
    "DATETIME_COLUMNS",
    "DATETIME_FORMAT",
    "FOCUS_VERSION",
    "MANDATORY_COLUMNS",
    "NAMES",
    "Column",
    "schema",
]
