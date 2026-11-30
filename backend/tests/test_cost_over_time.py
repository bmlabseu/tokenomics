"""The time-series endpoint.

Every other rollup collapses the window to one row, which left the SPA
reconstructing a chart from the FOCUS export. This is the surface that should
have existed.
"""

from __future__ import annotations

from datetime import date

import pytest

from analytics import queries
from analytics.queries import Window

pytestmark = pytest.mark.django_db


WINDOW = Window(tenant_id="1", start=date(2026, 8, 1), end=date(2026, 8, 31))


def _rows(*specs):
    return [
        {
            "bucket": bucket,
            "series": series,
            "cost_usd_micros": cost,
            "input_tokens": 0,
            "output_tokens": 0,
            "requests": 0,
        }
        for bucket, series, cost in specs
    ]


@pytest.fixture
def stub(monkeypatch):
    def _install(rows):
        monkeypatch.setattr(queries.TenantQuery, "run", lambda self, sql, params=None: list(rows))

    return _install


def test_buckets_are_returned_in_order_with_explicit_boundaries(stub):
    stub(
        _rows(
            (date(2026, 8, 2), "opus", 200),
            (date(2026, 8, 1), "opus", 100),
        )
    )

    result = queries.cost_over_time(WINDOW)

    assert [b["bucket_start"] for b in result["buckets"]] == ["2026-08-01", "2026-08-02"]


def test_series_are_stacked_per_bucket(stub):
    stub(
        _rows(
            (date(2026, 8, 1), "opus", 100),
            (date(2026, 8, 1), "sonnet", 40),
        )
    )

    values = queries.cost_over_time(WINDOW)["buckets"][0]["values"]

    assert values == {"opus": 100, "sonnet": 40}


def test_the_tail_is_folded_not_truncated(stub):
    """A stacked total that silently omits series is worse than a crowded one."""
    stub(_rows(*[(date(2026, 8, 1), f"model-{i}", 100 - i) for i in range(9)]))

    result = queries.cost_over_time(WINDOW, max_series=3)
    values = result["buckets"][0]["values"]

    assert queries.OTHER in result["series"]
    assert sum(values.values()) == sum(100 - i for i in range(9)), "Folding lost cost"
    assert len(values) == 4


def test_no_other_bucket_when_everything_fits(stub):
    stub(_rows((date(2026, 8, 1), "opus", 100)))

    assert queries.OTHER not in queries.cost_over_time(WINDOW, max_series=3)["series"]


def test_granularity_and_group_by_are_allowlisted(stub):
    """They are interpolated, not bound -- ClickHouse takes a function name here."""
    stub([])

    for bad in ("; DROP TABLE agg_developer_daily", "toStartOfYear", ""):
        with pytest.raises(ValueError):
            queries.cost_over_time(WINDOW, granularity=bad)
        with pytest.raises(ValueError):
            queries.cost_over_time(WINDOW, group_by=bad)


def test_the_query_is_still_tenant_scoped():
    """Formatting the granularity in must not break the guard's assertion."""
    from analytics.guard import TenantQuery

    sql = queries.COST_OVER_TIME.format(bucket="toDate", group_expr="model")
    TenantQuery._assert_scoped(sql)


def test_the_envelope_marks_cost_estimated(stub):
    stub(_rows((date(2026, 8, 1), "opus", 100)))

    result = queries.cost_over_time(WINDOW)

    assert result["estimated"] is True
    assert result["unit"] == "usd_micros"


@pytest.mark.parametrize(
    "granularity,expected",
    [("day", "toDate"), ("week", "toMonday"), ("month", "toStartOfMonth")],
)
def test_each_granularity_maps_to_a_clickhouse_function(granularity, expected):
    assert queries._BUCKET[granularity] == expected
