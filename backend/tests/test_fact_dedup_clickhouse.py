"""Replayed batches are free: fact_api_request deduplicates by request_uid.

Migration 0025 made `fact_api_request` a ReplacingMergeTree keyed on
`(tenant_id, toDate(ts), session_id, ts, request_uid)`. These tests insert the
same `event_raw` row twice -- exactly what an OTLP exporter does when it
retries a batch it never got an ack for -- and check that a `FINAL`-aware
reader sees one fact, not two, and that `reconcile_smoke` (which is exactly
such a reader) does not raise a false alarm over its own replay.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import clickhouse_connect
import pytest
from django.conf import settings
from django.utils import timezone

from analytics import guard
from analytics.management.commands.reconcile_smoke import Command
from analytics.tasks import rebuild
from tenants.models import Tenant
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

REPO = harness.REPO


@pytest.fixture
def tenant():
    return uuid4().hex[:12]


@pytest.fixture
def t0():
    # event_raw has a 90-day TTL (its own retention, distinct from
    # fact_api_request's 400 days) -- a fixed historical constant like the
    # other harness fixtures use would age out of it as real time passes and
    # silently insert nothing, which is exactly what happened here during
    # development. `test_analytics_mirrors.py` avoids the same trap by
    # timestamping relative to `timezone.now()`.
    return timezone.now() - timedelta(hours=1)


def test_a_replayed_event_produces_one_fact_after_final(ch, tenant, t0):
    # Neither call supplies event_uid, so both rows take the same writer-owned
    # default (migration 0020) -- exactly what a byte-identical replay of the
    # same export looks like once it reaches event_raw. Two separate `insert`
    # calls, not one call with both rows: a real replay lands in a different
    # batch (a different part on disk), and `optimize_on_insert` -- on by
    # default -- already collapses same-key duplicates *within* a single
    # insert block, which would make this test pass without exercising the
    # `FINAL` path a cross-part replay actually needs.
    replayed = ch.event(tenant, "s", t0, cost=100)
    ch.insert("event_raw", [replayed], harness.EVENT_COLUMNS)
    ch.insert("event_raw", [replayed], harness.EVENT_COLUMNS)

    raw_count = ch.rows(
        f"SELECT count() AS n FROM {ch.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND session_id = 's'",
        tenant_id=tenant,
    )[0]["n"]
    deduped_count = ch.rows(
        f"SELECT count() AS n FROM {ch.database}.fact_api_request FINAL "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND session_id = 's'",
        tenant_id=tenant,
    )[0]["n"]

    # The replay really did land twice -- this is not a test of the writer's
    # own dedup, which does not exist; it is the fact table itself.
    assert raw_count == 2
    assert deduped_count == 1


@pytest.mark.django_db
def test_reconcile_smoke_does_not_drift_on_a_replay(ch, ch_conn, monkeypatch, tenant, t0):
    """Before migration 0025 this would have failed: rebuild()'s rollup summed
    the raw (undeduplicated) table, and reconcile_smoke's own fact-side query
    did the same, so the two happened to agree by both being wrong. Doubling
    the query engine's exposure to a replay (adding FINAL to one side only)
    would have made this *fail* instead -- both sides have to dedupe, or the
    invoice-facing rollup and the alarm meant to protect it disagree about
    what "correct" means."""
    tenant_obj = Tenant.objects.create(slug=f"t{uuid4().hex[:8]}", name="Acme")
    tenant_id = str(tenant_obj.pk)

    replayed = ch.event(tenant_id, "s", t0, cost=100)
    ch.insert("event_raw", [replayed], harness.EVENT_COLUMNS)
    ch.insert("event_raw", [replayed], harness.EVENT_COLUMNS)  # a separate batch: the replay

    rebuild(ch.client, tenant_id, t0.date(), t0.date(), database=ch.database)

    # TenantQuery reads through analytics.guard's process-wide client, so it
    # has to be pointed at this test's throwaway database (test_rollups.py's
    # pattern), or reconcile_smoke reaches whatever database the environment
    # defaults to instead of the one this test just populated.
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )

    drift = Command()._check_day(t0.date())

    assert drift == []
