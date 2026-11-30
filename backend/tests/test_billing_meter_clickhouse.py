"""Meter correctness against a real ClickHouse.

Mocking it gives false confidence about exactly what `measure()` depends on:
`uniqExactIf` over raw `fact_api_request` rows, no AggregateFunction states
involved here (unlike the daily rollups), but still worth pinning against a
real server rather than trusting the SQL by inspection.
"""

from __future__ import annotations

from datetime import date, datetime
from uuid import uuid4

import clickhouse_connect
import pytest
from django.conf import settings

from analytics import guard
from billing import meter
from connectors.agent_spend import COLUMNS as FACT_COLUMNS
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

T0 = datetime(2026, 8, 10, 10, 0)
PERIOD = date(2026, 8, 1)


@pytest.fixture
def store(ch, ch_conn, monkeypatch):
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


def _row(tenant: str, developer_id: str, *, ts=T0, subject_type="person") -> list:
    return [
        tenant,
        ts,
        "",  # session_id
        str(uuid4()),  # request_uid
        f"{developer_id}@acme.example",  # user_email
        "",  # user_account_uuid
        "",  # organization_id
        "claude-sonnet-4-5",  # model
        10,  # input_tokens
        5,  # output_tokens
        0,  # cost_usd_vendor_micros
        100,  # cost_usd_derived_micros
        0,  # duration_ms
        str(uuid4()),  # request_id
        "platform",  # team_id
        developer_id,
        "claude_code",  # tool
        "cli",  # context_source
        "",  # billing_mode
        subject_type,
        "svc-a" if subject_type == "agent" else "",  # agent_service
        "prod" if subject_type == "agent" else "",  # agent_environment
        "platform" if subject_type == "agent" else "",  # owning_team
        "",  # customer
        "",  # repo_key -- undeclared; clickhouse/migrations/0027_agent_repo_linkage.sql
        0,  # pr_number
    ]


def test_measure_counts_distinct_developers_and_all_requests(store):
    tenant = uuid4().hex[:12]
    store.insert(
        "fact_api_request",
        [
            _row(tenant, "dev-a"),
            _row(tenant, "dev-a"),
            _row(tenant, "dev-b"),
        ],
        FACT_COLUMNS,
    )

    seats, requests, digest = meter.measure(tenant, PERIOD)
    assert seats == 2
    assert requests == 3
    assert digest  # a stable, non-empty fingerprint


def test_measure_excludes_production_agent_rows_from_the_seat_count(store):
    tenant = uuid4().hex[:12]
    store.insert(
        "fact_api_request",
        [
            _row(tenant, "dev-a"),
            _row(tenant, "svc-a-service", subject_type="agent"),
        ],
        FACT_COLUMNS,
    )

    seats, requests, _ = meter.measure(tenant, PERIOD)
    # The agent row still counts as a request (the pooled allowance is about
    # requests made, not about who is a billable person) but must not turn a
    # deployed service into a seat.
    assert seats == 1
    assert requests == 2


def test_measure_excludes_the_reserved_attribution_buckets_from_seats(store):
    tenant = uuid4().hex[:12]
    store.insert(
        "fact_api_request",
        [
            _row(tenant, "dev-a"),
            _row(tenant, "__unallocated__"),
            _row(tenant, ""),
        ],
        FACT_COLUMNS,
    )

    seats, requests, _ = meter.measure(tenant, PERIOD)
    assert seats == 1
    assert requests == 3


def test_measure_is_scoped_to_the_given_month(store):
    tenant = uuid4().hex[:12]
    store.insert(
        "fact_api_request",
        [
            _row(tenant, "dev-a", ts=T0),
            _row(tenant, "dev-b", ts=datetime(2026, 9, 1, 0, 0)),
        ],
        FACT_COLUMNS,
    )

    seats, requests, _ = meter.measure(tenant, PERIOD)
    assert seats == 1
    assert requests == 1


def test_roll_meter_writes_a_row_from_real_clickhouse(store, make_tenant):
    tenant = make_tenant("acme-meter")
    store.insert(
        "fact_api_request",
        [_row(str(tenant.pk), "dev-a"), _row(str(tenant.pk), "dev-b")],
        FACT_COLUMNS,
    )

    result = meter.roll_meter(tenant, PERIOD)
    assert result.measured_seats == 2
    assert result.agent_requests == 2
    assert result.source_digest
