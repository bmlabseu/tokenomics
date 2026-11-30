"""Audit: is any of this reachable, and is a closed period actually closed?

The `xfail(strict=True)` tests below are defects found during the audit and
deliberately left visible: each one flips to a failure the moment it is fixed,
so nothing here can be quietly forgotten.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from analytics.guard import TenantQuery
from attribution.buckets import UNALLOCATED
from attribution.models import PeriodClosed
from attribution.periods import _SNAPSHOT_SQL, SnapshotRow, close_period, is_closed
from ingest.models import Session, SessionCommit
from vcs.matching import link_pull_request
from vcs.models import PullRequest, Repository, SessionPRLink

pytestmark = pytest.mark.django_db

REPO = "github.com/acme/app"
MARCH = datetime(2026, 3, 1, tzinfo=UTC)


def _rows():
    return [SnapshotRow("", REPO, 42, "dev-1", "platform", 10, 1_000_000, 100, 50, 0, 0)]


@pytest.fixture
def march_pr(tenant_a):
    repository = Repository.objects.create(tenant=tenant_a, repo_key=REPO)
    pr = PullRequest.objects.create(
        external_id="PR_fixture",
        tenant=tenant_a,
        repository=repository,
        number=42,
        head_branch="feature/a",
        base_branch="main",
        state=PullRequest.State.MERGED,
        opened_at=MARCH + timedelta(days=9),
        merged_at=MARCH + timedelta(days=10),
        commit_shas=["abc123"],
    )
    session = Session.objects.create(
        tenant=tenant_a,
        session_id="sess-march",
        started_at=MARCH + timedelta(days=9),
        last_seen_at=MARCH + timedelta(days=9, hours=2),
    )
    SessionCommit.objects.create(
        tenant=tenant_a,
        session=session,
        repo_key=REPO,
        sha="abc123",
        observed_at=MARCH + timedelta(days=9, hours=1),
    )
    return pr


# ---------------------------------------------------------------------------
# Closed periods
# ---------------------------------------------------------------------------


def test_close_marks_the_month_and_only_that_month(tenant_a):
    close_period(tenant_a, MARCH.date(), facts=_rows())

    assert is_closed(tenant_a, MARCH + timedelta(days=20))
    assert not is_closed(tenant_a, MARCH + timedelta(days=40))


def test_a_closed_period_cannot_be_re_attributed(tenant_a, march_pr):
    assert link_pull_request(march_pr) == 1
    close_period(tenant_a, MARCH.date(), facts=_rows())

    with pytest.raises(PeriodClosed):
        link_pull_request(march_pr)


def test_re_attributing_a_closed_month_leaves_the_links_untouched(tenant_a, march_pr):
    """The refusal must not be partial: nothing is deleted before it raises."""
    link_pull_request(march_pr)
    close_period(tenant_a, MARCH.date(), facts=_rows())

    before = SessionPRLink.objects.get().pk
    with pytest.raises(PeriodClosed):
        link_pull_request(march_pr)

    assert SessionPRLink.objects.get().pk == before


# ---------------------------------------------------------------------------
# The close snapshot still honours the tenant-scoping invariant
# ---------------------------------------------------------------------------


def test_the_close_snapshot_query_is_tenant_scoped_and_never_interpolated():
    """`read_snapshot` runs outside TenantQuery, so assert the rule by hand."""
    sql = _SNAPSHOT_SQL.format(db="tokenomics", unallocated=UNALLOCATED)
    TenantQuery._assert_scoped(sql)


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


# Was xfail(strict=True) while the beat schedule named six tasks nobody wrote.
# Fixed; the standing guard now lives in test_celery_wiring.py.
def test_every_scheduled_task_name_is_registered():
    from django.apps import apps

    from config.celery import app

    app.autodiscover_tasks(lambda: [config.name for config in apps.get_app_configs()], force=True)
    scheduled = {entry["task"] for entry in app.conf.beat_schedule.values()}

    assert scheduled <= set(app.tasks)


def test_the_litellm_poller_is_scheduled():
    """Was recorded as a defect: the connector existed but nothing drove it."""
    from config.celery import app

    scheduled = {entry["task"] for entry in app.conf.beat_schedule.values()}
    assert "connectors.litellm.poll_all_tenants" in scheduled
