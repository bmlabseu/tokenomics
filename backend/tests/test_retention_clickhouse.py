"""Retention against a real server, because deletion is the claim.

Every other test here checks what the job intends. This one checks that rows
actually leave, that the boundary lands where the policy says, and -- the part
that would be catastrophic and silent -- that one tenant's shortened retention
does not touch anybody else's data.

ALTER ... DELETE is a mutation, so these run it with `mutations_sync=1`. In
production it is fired asynchronously; a test that asserted on an unapplied
mutation would pass whatever the WHERE clause said.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tenants.models import DataPolicy, Tenant
from tenants.tasks import enforce_retention
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

EVENT_COLUMNS = harness.EVENT_COLUMNS

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch


def run(ch, **kwargs) -> dict:
    return enforce_retention(database=ch.database, client=ch.client, mutations_sync=1, **kwargs)


def surviving(ch, tenant_id) -> int:
    rows = ch.rows(
        f"SELECT count() AS n FROM {ch.database}.event_raw "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=str(tenant_id),
    )
    return rows[0]["n"]


@pytest.fixture
def tenants(db, ch):
    """Two tenants, each with a week-old row and a fresh one."""
    short = Tenant.objects.create(slug="short-memory", name="Short")
    keeps = Tenant.objects.create(slug="long-memory", name="Long")

    now = timezone.now()
    ch.insert(
        "event_raw",
        [
            ch.event(str(short.pk), "s-old", now - timedelta(days=7)),
            ch.event(str(short.pk), "s-new", now - timedelta(hours=1)),
            ch.event(str(keeps.pk), "k-old", now - timedelta(days=7)),
            ch.event(str(keeps.pk), "k-new", now - timedelta(hours=1)),
        ],
        EVENT_COLUMNS,
    )
    return short, keeps


def test_rows_past_the_policy_are_actually_deleted(ch, tenants):
    short, _ = tenants
    DataPolicy.objects.filter(tenant=short).update(raw_event_retention_days=1)

    run(ch)

    assert surviving(ch, short.pk) == 1, "the week-old row should be gone"


def test_rows_inside_the_policy_survive(ch, tenants):
    short, _ = tenants
    DataPolicy.objects.filter(tenant=short).update(raw_event_retention_days=1)

    run(ch)

    rows = ch.rows(
        f"SELECT session_id FROM {ch.database}.event_raw "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=str(short.pk),
    )
    assert [row["session_id"] for row in rows] == ["s-new"]


def test_one_tenants_retention_never_reaches_another(ch, tenants):
    """The failure this would cause is silent, permanent and unrecoverable."""
    short, keeps = tenants
    DataPolicy.objects.filter(tenant=short).update(raw_event_retention_days=1)

    run(ch)

    assert surviving(ch, keeps.pk) == 2, "a tenant who changed nothing lost data"


def test_a_tenant_at_the_default_is_untouched(ch, tenants):
    """Switching the job on must change nothing until somebody asks it to."""
    _, keeps = tenants

    result = run(ch)

    assert result["statements"] == 0
    assert surviving(ch, keeps.pk) == 2


def test_the_job_reports_what_it_did(ch, tenants):
    """A destructive job whose only output is "succeeded" cannot be audited."""
    short, _ = tenants
    DataPolicy.objects.filter(tenant=short).update(raw_event_retention_days=1)

    result = run(ch)

    # event_raw and metric_raw: the two tables raw_event_retention_days governs.
    assert result["statements"] == 2
    assert result["tenants_failed"] == 0


def test_it_is_safe_to_run_twice(ch, tenants):
    """Beat retries, and a mutation that has already applied must not error."""
    short, _ = tenants
    DataPolicy.objects.filter(tenant=short).update(raw_event_retention_days=1)

    run(ch)
    run(ch)

    assert surviving(ch, short.pk) == 1


def test_shortening_facts_does_not_shorten_the_audit_trail(ch, tenants):
    """The three grains are governed separately, and this is why that matters:
    a customer trimming dashboard history must not lose the source everything
    is rebuilt from."""
    short, _ = tenants
    DataPolicy.objects.filter(tenant=short).update(fact_retention_days=1)

    run(ch)

    assert surviving(ch, short.pk) == 2
