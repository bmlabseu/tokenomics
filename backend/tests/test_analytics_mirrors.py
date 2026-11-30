"""Postgres -> ClickHouse mirrors, end to end.

`vcs.matching` has always produced a confidence ladder that no query could read.
These tests follow one session from a git commit to the number a dashboard would
show, through the real mirror tasks and the real view.
"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from django.utils import timezone

from ingest.models import Session, SessionCommit, SessionInterval
from ingest.tasks import OPEN_INTERVAL_END, close_stale_sessions, mirror_session_intervals
from tenants.models import Tenant
from tests import test_analytics_clickhouse as harness
from vcs.matching import link_pull_request
from vcs.models import PullRequest, Repository, SessionPRLink
from vcs.tasks import mirror_pr_links

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

EVENT_COLUMNS = harness.EVENT_COLUMNS
REPO = harness.REPO

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch


@pytest.fixture
def now():
    return timezone.now()


@pytest.fixture
def session(now):
    tenant = Tenant.objects.create(slug=f"t{now.timestamp():.0f}", name="Acme")
    return Session.objects.create(
        tenant=tenant,
        session_id="sess-1",
        started_at=now - timedelta(hours=2),
        last_seen_at=now,
    )


def test_mirrored_intervals_drive_the_asof_join(ch, session, now):
    switch = now - timedelta(hours=1)
    SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="feature/a",
        valid_from=now - timedelta(hours=2),
        valid_to=switch,
    )
    SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=1,
        repo_key=REPO,
        branch="feature/b",
        valid_from=switch,
        valid_to=None,
    )

    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 2

    tenant_id = str(session.tenant.pk)
    ch.insert(
        "event_raw",
        [
            ch.event(tenant_id, session.session_id, now - timedelta(minutes=90), cost=100),
            ch.event(tenant_id, session.session_id, now - timedelta(minutes=30), cost=200),
        ],
        EVENT_COLUMNS,
    )

    rows = ch.attributed(tenant_id)
    assert [row["branch"] for row in rows] == ["feature/a", "feature/b"]

    mirrored = ch.rows(
        f"SELECT branch, valid_to FROM {ch.database}.session_interval FINAL "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} ORDER BY seq",
        tenant_id=tenant_id,
    )
    # An open interval has to be representable: the column is not nullable, and a
    # zero timestamp would read as "closed in 1970".
    assert mirrored[1]["valid_to"].year == OPEN_INTERVAL_END.year


def test_mirror_covers_an_offline_laptop_flush(ch, session, now):
    """A spool flushed days late is a brand-new row, not a recent session.

    The mirror previously filtered on `session.last_seen_at`, which an offline
    flush leaves pointing days in the past -- so the interval was silently never
    copied and the ASOF join billed the stretch to the repo the session had open
    before it. Keying on insertion time (created_at) is what fixes that.
    """
    interval = SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="feature/offline",
        valid_from=now - timedelta(days=5),
        valid_to=None,
    )
    # Session appears stale by the old filter, yet the row was just inserted.
    session.last_seen_at = now - timedelta(days=5)
    session.save(update_fields=["last_seen_at"])
    interval.created_at = now
    interval.save(update_fields=["created_at"])

    assert mirror_session_intervals(ch=ch.client, database=ch.database) == 1


def test_close_stale_sessions_closes_at_last_seen_not_at_now(ch, session, now):
    session.last_seen_at = now - timedelta(hours=3)
    session.save(update_fields=["last_seen_at"])
    interval = SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="main",
        valid_from=now - timedelta(hours=4),
        valid_to=None,
    )

    assert close_stale_sessions(ch=ch.client, database=ch.database) == 1

    interval.refresh_from_db()
    session.refresh_from_db()
    # Billing the gap between the last hook record and this sweep would inflate
    # exactly the number customers check hardest.
    assert interval.valid_to == session.last_seen_at
    assert session.ended_at == session.last_seen_at


def test_commit_match_survives_the_mirror_and_reaches_the_view(ch, session, now):
    repository = Repository.objects.create(tenant=session.tenant, repo_key=REPO)
    pr = PullRequest.objects.create(
        external_id="PR_fixture",
        tenant=session.tenant,
        repository=repository,
        number=42,
        head_branch="feature/a",
        base_branch="main",
        state=PullRequest.State.OPEN,
        opened_at=now - timedelta(days=1),
        commit_shas=["abc123"],
    )
    SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        sha="abc123",
        observed_at=now - timedelta(hours=1),
    )

    assert link_pull_request(pr) == 1
    assert SessionPRLink.objects.get().method == SessionPRLink.Method.COMMIT_SHA
    assert mirror_pr_links(ch=ch.client, database=ch.database) == 1

    tenant_id = str(session.tenant.pk)
    ch.insert(
        "event_raw",
        [ch.event(tenant_id, session.session_id, now - timedelta(minutes=30), cost=4200)],
        EVENT_COLUMNS,
    )

    rows = ch.attributed(tenant_id)
    assert [(row["pr_number"], row["attribution"]) for row in rows] == [(42, "commit_exact")]
    assert rows[0]["cost_usd_derived_micros"] == 4200


def test_a_branch_switch_splits_the_sessions_cost_between_two_prs(ch, session, now):
    """Invariant 7 end to end: the ASOF join places each request on the
    interval that was active when it was billed, and the link windows keep
    each PR to its own slice. The two PR totals must sum to the session."""
    repository = Repository.objects.create(tenant=session.tenant, repo_key=REPO)
    start = now - timedelta(hours=3)
    switch = start + timedelta(minutes=20)
    end = switch + timedelta(hours=2)

    SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=0,
        repo_key=REPO,
        branch="feature/x",
        valid_from=start,
        valid_to=switch,
    )
    SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=1,
        repo_key=REPO,
        branch="feature/y",
        valid_from=switch,
        valid_to=end,
    )
    prs = {}
    for number, branch in ((1, "feature/x"), (2, "feature/y")):
        prs[number] = PullRequest.objects.create(
            external_id=f"PR_{number}",
            tenant=session.tenant,
            repository=repository,
            number=number,
            head_branch=branch,
            base_branch="main",
            state=PullRequest.State.OPEN,
            opened_at=start,
            commit_shas=[],
        )
        assert link_pull_request(prs[number]) == 1

    assert mirror_session_intervals(ch=ch.client, database=ch.database) >= 2
    assert mirror_pr_links(ch=ch.client, database=ch.database) == 2

    tenant_id = str(session.tenant.pk)
    ch.insert(
        "event_raw",
        [
            ch.event(tenant_id, session.session_id, start + timedelta(minutes=10), cost=1_000),
            ch.event(tenant_id, session.session_id, switch + timedelta(minutes=30), cost=2_000),
            ch.event(tenant_id, session.session_id, switch + timedelta(minutes=90), cost=3_000),
        ],
        EVENT_COLUMNS,
    )

    rows = ch.attributed(tenant_id)
    by_pr = {}
    for row in rows:
        by_pr[row["pr_number"]] = by_pr.get(row["pr_number"], 0) + row["cost_usd_derived_micros"]

    assert by_pr == {1: 1_000, 2: 5_000}
    assert sum(by_pr.values()) == 6_000
    assert {row["attribution"] for row in rows} == {"branch_inferred"}


def test_a_retracted_link_stops_billing_the_pr(ch, session, now):
    """link_pull_request drops a link in Postgres when the evidence goes away.
    The mirror must drop it in ClickHouse too, or argMax keeps picking the
    stale, higher-confidence link forever."""
    repository = Repository.objects.create(tenant=session.tenant, repo_key=REPO)
    pr = PullRequest.objects.create(
        external_id="PR_fixture",
        tenant=session.tenant,
        repository=repository,
        number=42,
        head_branch="feature/a",
        base_branch="main",
        state=PullRequest.State.OPEN,
        opened_at=now - timedelta(days=1),
        commit_shas=["abc123"],
    )
    commit = SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        sha="abc123",
        observed_at=now - timedelta(hours=1),
    )
    assert link_pull_request(pr) == 1
    assert mirror_pr_links(ch=ch.client, database=ch.database) == 1

    tenant_id = str(session.tenant.pk)
    ch.insert(
        "event_raw",
        [ch.event(tenant_id, session.session_id, now - timedelta(minutes=30), cost=4200)],
        EVENT_COLUMNS,
    )
    assert [row["pr_number"] for row in ch.attributed(tenant_id)] == [42]

    # The evidence goes away: a force-push rewrote the PR's commits.
    commit.delete()
    pr.commit_shas = ["ffffff"]
    pr.save(update_fields=["commit_shas"])
    assert link_pull_request(pr) == 0
    assert not SessionPRLink.objects.filter(pull_request=pr).exists()

    # session_pr_link.updated_at is a plain DateTime (second resolution); cross
    # a second boundary so the tombstone's version is unambiguously newer than
    # the live row's from the mirror call above.
    time.sleep(1.1)
    mirror_pr_links(ch=ch.client, database=ch.database)

    # The `session` fixture creates no SessionInterval, so once the link is
    # retracted there is no repo signal left at all -- not "repo_only" but
    # "unattributed", with an empty repo_key.
    rows = ch.attributed(tenant_id)
    assert [(row["pr_number"], row["attribution"]) for row in rows] == [(0, "unattributed")]


def test_a_relink_after_retraction_is_not_poisoned_by_the_tombstone(ch, session, now):
    """A tombstone must not stick once the link comes back with a newer row."""
    repository = Repository.objects.create(tenant=session.tenant, repo_key=REPO)
    pr = PullRequest.objects.create(
        external_id="PR_fixture2",
        tenant=session.tenant,
        repository=repository,
        number=43,
        head_branch="feature/a",
        base_branch="main",
        state=PullRequest.State.OPEN,
        opened_at=now - timedelta(days=1),
        commit_shas=["abc123"],
    )
    commit = SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        sha="abc123",
        observed_at=now - timedelta(hours=1),
    )
    assert link_pull_request(pr) == 1
    assert mirror_pr_links(ch=ch.client, database=ch.database) == 1

    # Retract it.
    commit.delete()
    pr.commit_shas = ["ffffff"]
    pr.save(update_fields=["commit_shas"])
    assert link_pull_request(pr) == 0
    mirror_pr_links(ch=ch.client, database=ch.database)

    # The evidence comes back (e.g. the force-push is reverted).
    commit = SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        sha="abc123",
        observed_at=now - timedelta(minutes=45),
    )
    pr.commit_shas = ["abc123"]
    pr.save(update_fields=["commit_shas"])
    assert link_pull_request(pr) == 1
    # The relink already superseded the retraction in Postgres, so the mirror
    # must not tombstone it: emitting both in the same call would write the
    # live row and a tombstone for the same ClickHouse key with the identical
    # `now`, tying on the ReplacingMergeTree version column.
    assert mirror_pr_links(ch=ch.client, database=ch.database) == 1

    tenant_id = str(session.tenant.pk)
    ch.insert(
        "event_raw",
        [ch.event(tenant_id, session.session_id, now - timedelta(minutes=30), cost=1500)],
        EVENT_COLUMNS,
    )
    rows = ch.attributed(tenant_id)
    assert [(row["pr_number"], row["attribution"]) for row in rows] == [(43, "commit_exact")]
