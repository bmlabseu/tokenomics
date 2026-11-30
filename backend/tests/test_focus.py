"""The FOCUS 1.4 dataset: column contract, the format allowlist, and the API.

Nothing here needs ClickHouse. What it protects is the contract that the view,
the projection, the exporter and the response all read from one list -- and the
two places a caller-supplied string could reach SQL or another tenant's rows.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest
from django.conf import settings
from focus import columns, export, queries, storage, views

from analytics.ch_migrations import MIGRATIONS_DIR
from analytics.guard import UnscopedQuery
from tenants.models import DataPolicy

pytestmark = pytest.mark.django_db

TODAY = date(2026, 5, 12)
WINDOW = queries.Window(tenant_id="42", start=TODAY - timedelta(days=1), end=TODAY)

# `AS <alias>` at the end of a select-list item. The trailing comma-or-newline
# keeps `CAST(NULL AS Nullable(String))` out; the same-line separator keeps the
# `CREATE VIEW ... AS\nSELECT` header out.
_ALIAS = re.compile(r"\bAS[ \t]+(\w+)[ \t]*(?:,|\n)")


def view_aliases() -> set[str]:
    sql = (MIGRATIONS_DIR / "0009_focus_export.sql").read_text()
    return set(_ALIAS.findall(sql))


# ---------------------------------------------------------------------------
# The column contract
# ---------------------------------------------------------------------------


def test_the_view_and_the_contract_define_exactly_the_same_columns():
    """The whole point of columns.py: one list, four consumers.

    A column added to the ClickHouse view and not to the contract is invisible
    to the API; one added to the contract and not to the view breaks every row.
    """
    emitted = {alias for alias in view_aliases() if alias[:1].isupper() or alias.startswith("x_")}
    assert emitted == set(columns.NAMES)


def test_the_view_exposes_the_columns_the_where_clause_binds():
    assert {"tenant_id", "charge_day"} <= view_aliases()


def test_every_column_is_projected_under_its_own_name():
    projection = queries.projection()
    for column in columns.COLUMNS:
        assert f"AS `{column.name}`" in projection


def test_focus_required_columns_are_present_and_typed():
    """The 1.4 Mandatory set, spelled out rather than derived from the contract.

    Deriving the expectation from COLUMNS would make this test agree with any
    mistake in COLUMNS, which is the mistake it exists to catch.
    """
    required = {
        "BilledCost": columns.DECIMAL,
        "BillingAccountId": columns.STRING,
        "BillingAccountName": columns.STRING,
        "BillingCurrency": columns.STRING,
        "BillingPeriodEnd": columns.DATETIME,
        "BillingPeriodStart": columns.DATETIME,
        "ChargeCategory": columns.STRING,
        "ChargeClass": columns.STRING,
        "ChargeDescription": columns.STRING,
        "ChargePeriodEnd": columns.DATETIME,
        "ChargePeriodStart": columns.DATETIME,
        "ContractedCost": columns.DECIMAL,
        "EffectiveCost": columns.DECIMAL,
        "HostProviderName": columns.STRING,
        "InvoiceIssuerName": columns.STRING,
        "ListCost": columns.DECIMAL,
        "PricingQuantity": columns.DECIMAL,
        "PricingUnit": columns.STRING,
        "ServiceCategory": columns.STRING,
        "ServiceName": columns.STRING,
        "ServiceProviderName": columns.STRING,
    }

    for name, datatype in required.items():
        column = columns.BY_NAME[name]
        assert column.datatype == datatype, name
        assert column.level == columns.MANDATORY, name

    assert set(required) <= set(columns.MANDATORY_COLUMNS)


def test_columns_removed_in_1_4_are_not_emitted():
    """ProviderName and PublisherName were deprecated in 1.3 and removed in 1.4."""
    assert "ProviderName" not in columns.NAMES
    assert "PublisherName" not in columns.NAMES


def test_charge_class_is_nullable_because_only_correction_is_allowed():
    assert columns.BY_NAME["ChargeClass"].nullable


def test_our_columns_travel_in_the_spec_sanctioned_prefix():
    custom = [column for column in columns.COLUMNS if column.is_custom]
    assert {column.name for column in custom} >= {
        "x_TokenomicsAttributionConfidence",
        "x_TokenomicsAttributionMethod",
        "x_TokenomicsCommitSha",
        "x_TokenomicsPullRequest",
        "x_TokenomicsSubjectType",
    }
    assert all(column.name.startswith("x_Tokenomics") for column in custom)


def test_focus_columns_never_collide_with_the_custom_prefix():
    spec = [column for column in columns.COLUMNS if not column.is_custom]
    assert all(not column.name.startswith("x_") for column in spec)


def test_the_datetime_format_is_a_clickhouse_pattern_not_a_strftime_one():
    """In ClickHouse `%i` is minutes and `%M` is the full month name.

    The strftime spelling emits `2026-05-12T00:May:00Z` and raises nothing.
    """
    assert "%M" not in columns.DATETIME_FORMAT
    assert columns.DATETIME_FORMAT == "%Y-%m-%dT%H:%i:%SZ"


def test_schema_metadata_covers_every_column_in_order():
    schema = columns.schema()
    assert [entry["ColumnName"] for entry in schema] == list(columns.NAMES)
    assert all(entry["DataType"] and "AllowsNulls" in entry for entry in schema)


# ---------------------------------------------------------------------------
# The format allowlist
# ---------------------------------------------------------------------------


def test_sql_refuses_an_unknown_format_rather_than_interpolating_it():
    hostile = "CSV\nSETTINGS max_rows_to_read=0"
    with pytest.raises(ValueError, match="Refusing to interpolate"):
        queries.sql(WINDOW, fmt=hostile)


def test_every_allowed_format_reaches_the_statement():
    for fmt in queries.ALLOWED_FORMATS:
        assert queries.sql(WINDOW, fmt=fmt).rstrip().endswith(f"FORMAT {fmt}")


def test_the_formats_the_exporter_asks_for_are_all_allowlisted():
    asked = {ch_format for ch_format, _, _ in export.FORMATS.values()} | {"CSVWithNames"}
    assert asked <= queries.ALLOWED_FORMATS


def test_no_format_clause_when_none_is_asked_for():
    assert "FORMAT" not in queries.sql(WINDOW)


# ---------------------------------------------------------------------------
# Tenant scoping
# ---------------------------------------------------------------------------


def test_the_projection_binds_tenant_dates_and_paging():
    statement = queries.sql(WINDOW)
    for parameter in ("{tenant_id:String}", "{start:Date}", "{end:Date}", "{limit:UInt32}"):
        assert parameter in statement


def test_the_guard_still_refuses_unscoped_focus_sql():
    with pytest.raises(UnscopedQuery):
        queries.FocusQuery("42").run("SELECT count() FROM v_focus_cost_and_usage")


def test_the_bytes_path_does_not_route_around_the_guard(monkeypatch):
    """`raw()` builds its own statement, so it needs its own proof."""
    monkeypatch.setattr(queries, "sql", lambda window, **kwargs: "SELECT 1 FORMAT CSV")

    with pytest.raises(UnscopedQuery):
        queries.FocusQuery("42").raw(WINDOW, fmt="CSV", limit=1, offset=0)


# ---------------------------------------------------------------------------
# Virtual currency
# ---------------------------------------------------------------------------


def test_virtual_currency_swaps_the_pricing_currency_to_tokens():
    projection = queries.projection(virtual_currency=True)
    assert "'Tokens' AS `PricingCurrency`" in projection
    assert "`PricingQuantity` AS `PricingCurrencyEffectiveCost`" in projection


def test_the_default_pricing_currency_stays_the_national_one():
    projection = queries.projection()
    assert "'Tokens' AS `PricingCurrency`" not in projection
    assert "`PricingCurrency` AS `PricingCurrency`" in projection


def test_virtual_currency_leaves_the_billing_currency_alone():
    # BillingCurrency MUST be a national currency, whichever reading of 1.2 the
    # caller asked for.
    assert "`BillingCurrency` AS `BillingCurrency`" in queries.projection(virtual_currency=True)


# ---------------------------------------------------------------------------
# The exporter
# ---------------------------------------------------------------------------


class FakeQuery:
    """Stands in for ClickHouse and records what it was asked for."""

    calls: list[tuple] = []

    def __init__(self, tenant_id, rows: int = 2):
        self.tenant_id = tenant_id
        self.rows = rows

    def count(self, window):
        return self.rows

    def page(self, window, *, limit, offset):
        FakeQuery.calls.append(("page", window, limit, offset))
        return [dict.fromkeys(columns.NAMES)]

    def raw(self, window, *, fmt, limit, offset):
        FakeQuery.calls.append(("raw", window, fmt, limit, offset))
        return f"{fmt}:{offset}\n".encode()


@pytest.fixture
def fake_query(monkeypatch):
    FakeQuery.calls = []
    monkeypatch.setattr(queries, "FocusQuery", FakeQuery)
    return FakeQuery


def test_csv_export_writes_the_header_exactly_once(fake_query):
    body, rows = export.render(WINDOW, "csv")

    formats = [call[2] for call in fake_query.calls if call[0] == "raw"]
    assert formats[0] == "CSVWithNames"
    assert all(fmt == "CSV" for fmt in formats[1:])
    assert rows == 2
    assert body


def test_parquet_refuses_a_window_it_cannot_frame(monkeypatch, fake_query):
    monkeypatch.setattr(export, "PARQUET_MAX_ROWS", 1)

    with pytest.raises(export.ExportTooLarge):
        export.render(WINDOW, "parquet")


def test_the_object_key_carries_the_dataset_version_and_window():
    key = export.object_key("acme", WINDOW, "csv", "focus")

    assert key.startswith(f"focus/acme/{columns.DATASET}/2026-05-11_2026-05-12/")
    assert key.endswith(".csv")
    assert f"focus-{columns.FOCUS_VERSION}-" in key


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------


@pytest.fixture
def focus_tenant(make_tenant):
    """A tenant whose policy permits the grain FOCUS reports at.

    The dataset is per developer and per session, so a team-only tenant is
    refused it outright -- see test_focus_policy.py. These tests are about
    paging, formats and the column contract, so they need a tenant that gets as
    far as the query.
    """
    return make_tenant(
        "focus-co",
        reporting_granularity=DataPolicy.Granularity.INDIVIDUAL,
        min_group_size=1,
    )


@pytest.fixture
def member(client, make_user, make_member, focus_tenant):
    user = make_user("cfo@acme.example")
    make_member(user, focus_tenant)
    client.force_login(user)
    return user


@pytest.fixture
def url(focus_tenant):
    return f"/api/v1/orgs/{focus_tenant.slug}/focus"


def test_a_page_carries_the_rows_the_schema_and_the_paging(client, member, url, fake_query):
    response = client.get(url)

    assert response.status_code == 200
    body = response.json()
    assert body["focus_version"] == columns.FOCUS_VERSION
    assert body["dataset"] == columns.DATASET
    assert [entry["ColumnName"] for entry in body["schema"]] == list(columns.NAMES)
    assert set(body["results"][0]) == set(columns.NAMES)
    assert (body["count"], body["limit"], body["offset"]) == (2, queries.PAGE_SIZE, 0)


def test_the_window_is_scoped_to_the_tenant_in_the_path(
    client, member, url, focus_tenant, fake_query
):
    client.get(url)
    window = fake_query.calls[0][1]
    assert window.tenant_id == str(focus_tenant.pk)


def test_a_range_wider_than_the_cap_is_refused(client, member, url, fake_query):
    end = date(2026, 5, 12)
    start = end - timedelta(days=queries.MAX_RANGE_DAYS + 1)

    response = client.get(url, {"start": start.isoformat(), "end": end.isoformat()})

    assert response.status_code == 400
    assert str(queries.MAX_RANGE_DAYS) in response.content.decode()


def test_a_range_exactly_at_the_cap_is_allowed(client, member, url, fake_query):
    end = date(2026, 5, 12)
    start = end - timedelta(days=queries.MAX_RANGE_DAYS)

    response = client.get(url, {"start": start.isoformat(), "end": end.isoformat()})

    assert response.status_code == 200


def test_start_after_end_is_refused(client, member, url, fake_query):
    response = client.get(url, {"start": "2026-05-12", "end": "2026-05-01"})
    assert response.status_code == 400


def test_a_page_larger_than_the_cap_is_refused(client, member, url, fake_query):
    response = client.get(url, {"limit": queries.MAX_PAGE_SIZE + 1})

    assert response.status_code == 400
    assert not fake_query.calls, "the query must not run before the cap is applied"


def test_a_page_at_the_cap_is_allowed(client, member, url, fake_query):
    response = client.get(url, {"limit": queries.MAX_PAGE_SIZE, "offset": 5})

    assert response.status_code == 200
    _, _, limit, offset = fake_query.calls[0]
    assert (limit, offset) == (queries.MAX_PAGE_SIZE, 5)


def test_virtual_currency_is_off_unless_asked_for(client, member, url, fake_query):
    client.get(url)
    assert fake_query.calls[0][1].virtual_currency is False


def test_virtual_currency_true_reaches_the_query(client, member, url, fake_query):
    client.get(url, {"virtual_currency": "true"})
    assert fake_query.calls[0][1].virtual_currency is True


def test_a_foreign_tenant_gets_404_not_403(client, user_b, tenant_a, fake_query):
    """Restated here rather than left to the sweep: a 403 would leak the org."""
    client.force_login(user_b)

    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/focus")

    assert response.status_code == 404
    assert not fake_query.calls


def test_an_anonymous_caller_never_reaches_the_query(client, url, fake_query):
    response = client.get(url)
    assert response.status_code in (401, 403, 404)
    assert not fake_query.calls


# ---------------------------------------------------------------------------
# The export endpoint
# ---------------------------------------------------------------------------


@pytest.fixture
def export_url(focus_tenant):
    return f"/api/v1/orgs/{focus_tenant.slug}/focus/export"


@pytest.fixture
def configured_storage(monkeypatch):
    """These tests are about the view's handling of `export.run`'s result,
    which only runs at all when storage looks configured -- see
    `test_unconfigured_object_storage_downloads_instead` for the other
    branch. `FOCUS_S3_*` is unset in every test settings file, so this has to
    be forced rather than relied on."""
    monkeypatch.setattr(
        storage,
        "config",
        lambda: storage.Config(
            endpoint="http://minio:9000",
            bucket="focus",
            region="us-east-1",
            access_key="key",
            secret_key="secret",
        ),
    )


@pytest.fixture
def fake_export(monkeypatch, configured_storage):
    calls: list[tuple] = []

    def run(tenant_slug, window, fmt):
        calls.append((tenant_slug, window, fmt))
        return export.Export(
            location=f"s3://bucket/{tenant_slug}.{fmt}",
            key=f"{tenant_slug}.{fmt}",
            fmt=fmt,
            rows=7,
            bytes=1234,
        )

    monkeypatch.setattr(export, "run", run)
    return calls


def test_an_export_returns_the_object_location(client, member, export_url, fake_export):
    response = client.post(export_url, {"format": "parquet"}, content_type="application/json")

    assert response.status_code == 201
    body = response.json()
    assert body["location"] == "s3://bucket/focus-co.parquet"
    assert (body["format"], body["rows"], body["bytes"]) == ("parquet", 7, 1234)
    assert body["focus_version"] == columns.FOCUS_VERSION


def test_an_export_defaults_to_csv(client, member, export_url, fake_export):
    client.post(export_url, {}, content_type="application/json")
    assert fake_export[0][2] == "csv"


def test_an_export_honours_the_window_and_the_currency(client, member, export_url, fake_export):
    client.post(
        export_url,
        {"start": "2026-05-01", "end": "2026-05-02", "virtual_currency": True},
        content_type="application/json",
    )

    _, window, _ = fake_export[0]
    assert (window.start, window.end) == (date(2026, 5, 1), date(2026, 5, 2))
    assert window.virtual_currency is True


def test_an_unknown_export_format_is_refused(client, member, export_url, fake_export):
    response = client.post(export_url, {"format": "xlsx"}, content_type="application/json")

    assert response.status_code == 400
    assert not fake_export


def test_an_export_range_wider_than_the_cap_is_refused(client, member, export_url, fake_export):
    response = client.post(
        export_url,
        {"start": "2020-01-01", "end": "2026-05-12"},
        content_type="application/json",
    )

    assert response.status_code == 400
    assert not fake_export


def test_storage_that_stops_working_after_the_config_check_is_still_a_503(
    client, member, export_url, configured_storage, monkeypatch
):
    """The narrow case `storage.config().configured` cannot catch: it looked
    configured a moment ago and `export.run` still hit `StorageNotConfigured`
    (a credential rotated out from under a live process). This must stay a
    503, not the download fallback -- the caller asked for a bucket
    location, and downloading instead of erroring would be a silent change
    of what the endpoint returned."""

    def raise_it(*args, **kwargs):
        raise storage.StorageNotConfigured("no bucket")

    monkeypatch.setattr(export, "run", raise_it)

    response = client.post(export_url, {}, content_type="application/json")

    assert response.status_code == 503


def test_a_window_too_wide_to_frame_as_parquet_is_a_400(
    client, member, export_url, configured_storage, monkeypatch
):
    def raise_it(*args, **kwargs):
        raise export.ExportTooLarge("too many rows")

    monkeypatch.setattr(export, "run", raise_it)

    response = client.post(export_url, {"format": "parquet"}, content_type="application/json")

    assert response.status_code == 400


def test_unconfigured_object_storage_downloads_instead(
    client, member, export_url, fake_query, monkeypatch
):
    """docs/deployment.md: "object storage optional". A self-hoster who never
    set up MinIO or S3 must still be able to get the FOCUS file out, streamed
    straight back rather than answered with a bare 503."""
    monkeypatch.setattr(
        storage,
        "config",
        lambda: storage.Config(endpoint="", bucket="", region="", access_key="", secret_key=""),
    )

    response = client.post(export_url, {"format": "csv"}, content_type="application/json")

    assert response.status_code == 200
    assert response["Content-Type"] == "text/csv"
    assert response["Content-Disposition"].startswith("attachment; filename=")
    assert f"focus-{columns.FOCUS_VERSION}-" in response["Content-Disposition"]
    # FakeQuery.count() defaults to 2, so this also proves `render`'s row
    # count -- not a placeholder -- reached the response header.
    assert response["X-Focus-Rows"] == "2"
    # The body is the rendered dataset itself, not a JSON envelope describing
    # where to find it -- that is exactly the point of the fallback.
    assert response.content == b"CSVWithNames:0\n"


def test_the_unconfigured_download_is_a_parquet_content_type_for_parquet(
    client, member, export_url, fake_query, monkeypatch
):
    monkeypatch.setattr(
        storage,
        "config",
        lambda: storage.Config(endpoint="", bucket="", region="", access_key="", secret_key=""),
    )

    response = client.post(export_url, {"format": "parquet"}, content_type="application/json")

    assert response.status_code == 200
    assert response["Content-Type"] == "application/vnd.apache.parquet"
    assert response["Content-Disposition"].endswith('.parquet"')


def test_a_foreign_tenant_cannot_start_an_export(client, user_b, tenant_a, fake_export):
    client.force_login(user_b)

    response = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/focus/export", {}, content_type="application/json"
    )

    assert response.status_code == 404
    assert not fake_export


def test_the_export_endpoint_uses_the_export_throttle_scope():
    # A scope with no configured rate raises ImproperlyConfigured at request
    # time, so the declaration and the rate table have to agree.
    assert views.FocusExportView.throttle_scope == "export"
    assert "export" in settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
