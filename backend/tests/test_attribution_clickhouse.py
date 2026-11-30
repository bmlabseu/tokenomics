"""The attribution schema, against a real ClickHouse."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from attribution.periods import Correction, SnapshotRow, close_period, restate
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

T0 = harness.T0
REPO = harness.REPO
EVENT_COLUMNS = harness.EVENT_COLUMNS
INTERVAL_COLUMNS = harness.INTERVAL_COLUMNS
LINK_COLUMNS = harness.LINK_COLUMNS

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant

MARCH = date(2026, 3, 1)


def _rows():
    return [
        SnapshotRow("", REPO, 42, "dev-1", "platform", 10, 1_000_000, 100, 50, 0, 0),
        SnapshotRow("__unallocated__", "", 0, "dev-2", "platform", 4, 250_000, 40, 20, 0, 0),
    ]


def test_the_reserved_vocabulary_is_rows_not_nulls(ch):
    rows = ch.rows(
        f"SELECT bucket, reportable FROM {ch.database}.dim_bucket FINAL ORDER BY bucket"  # noqa: S608
    )
    by_bucket = {row["bucket"]: row["reportable"] for row in rows}

    assert set(by_bucket) == {"__unallocated__", "__shared__", "__idle__", "__filtered__"}
    # __filtered__ exists so the kept subjects' numbers do not move; it is never
    # displayed.
    assert by_bucket["__filtered__"] is False
    assert by_bucket["__unallocated__"] is True


def test_every_request_carries_a_bucket(ch, tenant):
    ch.insert(
        "session_interval",
        [[tenant, "s", 0, REPO, "feature/a", T0, T0 + timedelta(hours=2)]],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [[tenant, "s", 21, REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=2)]],
        LINK_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s", T0 + timedelta(minutes=30), cost=700),
            # No interval and no link: measured, but nothing to attribute it to.
            ch.event(tenant, "orphan", T0 + timedelta(minutes=40), cost=300),
        ],
        EVENT_COLUMNS,
    )

    rows = ch.rows(
        "SELECT session_id, bucket, is_exact "  # noqa: S608
        f"FROM {ch.database}.v_request_bucketed(tenant_id = {{tenant_id:String}}) "
        "WHERE tenant_id = {tenant_id:String} ORDER BY ts",
        tenant_id=tenant,
    )

    assert [(row["session_id"], row["bucket"]) for row in rows] == [
        ("s", ""),
        ("orphan", "__unallocated__"),
    ]
    assert rows[0]["is_exact"] == 1


@pytest.mark.django_db
def test_close_and_restate_round_trip_through_the_ledger(ch, make_tenant):
    tenant_obj = make_tenant(f"ledger{datetime.now(tz=UTC).timestamp():.0f}".replace(".", ""))
    tenant_id = str(tenant_obj.pk)

    close_period(tenant_obj, MARCH, facts=_rows(), ch=ch.client, database=ch.database)
    restate(
        tenant_obj,
        MARCH,
        # A correction names the full grain of the row it corrects, or the
        # ledger sums two rows instead of netting one.
        [
            Correction(
                from_micros=1_000_000,
                to_micros=900_000,
                repo_key=REPO,
                pr_number=42,
                developer_id="dev-1",
                team_id="platform",
            )
        ],
        reason="duplicate session removed",
        ch=ch.client,
        database=ch.database,
    )

    ledger = ch.rows(
        f"SELECT repo_key, pr_number, snapshot_total_micros, restated_total_micros, "  # noqa: S608
        f"cost_usd_derived_micros FROM {ch.database}.v_period_ledger "
        "WHERE tenant_id = {tenant_id:String} ORDER BY repo_key",
        tenant_id=tenant_id,
    )
    corrected = next(row for row in ledger if row["pr_number"] == 42)

    # The snapshot is untouched; the correction sits beside it as two legs that
    # net to -100_000.
    assert corrected["snapshot_total_micros"] == 1_000_000
    assert corrected["restated_total_micros"] == -100_000
    assert corrected["cost_usd_derived_micros"] == 900_000

    legs = ch.rows(
        f"SELECT kind, amount_micros FROM {ch.database}.restatement "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} ORDER BY seq",
        tenant_id=tenant_id,
    )
    assert [(leg["kind"], leg["amount_micros"]) for leg in legs] == [
        ("reversal", -1_000_000),
        ("reentry", 900_000),
    ]

    header = ch.rows(
        f"SELECT row_count, cost_usd_derived_micros FROM {ch.database}.closed_period FINAL "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant_id,
    )
    assert header[0]["cost_usd_derived_micros"] == 1_250_000
