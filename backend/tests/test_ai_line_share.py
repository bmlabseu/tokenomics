"""AI-assisted lines, attributed per file inside a commit.

The failure this exists to prevent is a whole pull request reading as "AI
written" because one line was. Attribution is per file within a commit: files
the agent actually edited count, the rest of the same commit does not.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from accounts.models import Role
from analytics import detail
from analytics.queries import Scope
from ingest.models import Session, SessionCommit, SessionFileTouch
from ingest.views import SessionContextView
from tenants.models import DataPolicy, Tenant

pytestmark = pytest.mark.django_db

REPO = "github.com/acme/app"

# repo_visible only turns on suppression for a rootcommit: key, so any role
# clears it for the ordinary repos this file exercises -- what matters here is
# that a Scope is threaded through at all, not which one.
SCOPE = Scope(
    policy=DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1),
    role=Role.OWNER,
)


@pytest.fixture
def session(db):
    tenant = Tenant.objects.create(slug="acme", name="Acme")
    return Session.objects.create(
        tenant=tenant,
        session_id="s1",
        started_at=datetime(2026, 8, 1, tzinfo=UTC),
        last_seen_at=datetime(2026, 8, 1, tzinfo=UTC),
    )


def touch(session, *paths):
    for path in paths:
        SessionFileTouch.objects.create(
            tenant=session.tenant,
            session=session,
            repo_key=REPO,
            path=path,
            last_touched_at=datetime(2026, 8, 1, tzinfo=UTC),
        )


def split(session, files):
    return SessionContextView._split_lines(session, REPO, files)


def test_only_files_the_agent_edited_count(session):
    """One assisted file in a three-file commit is not a 100% AI commit."""
    touch(session, "a.py")

    ai, other = split(
        session,
        [
            {"path": "a.py", "added": 100, "removed": 1},
            {"path": "b.py", "added": 10, "removed": 0},
            {"path": "c.py", "added": 5, "removed": 2},
        ],
    )

    assert ai == 101
    assert other == 17


def test_a_commit_with_no_agent_files_is_entirely_human(session):
    """A commit made while an agent ran is not automatically the agent's work."""
    touch(session, "untouched-by-this-commit.py")

    ai, other = split(session, [{"path": "hand-written.py", "added": 40, "removed": 0}])

    assert ai == 0
    assert other == 40


def test_removals_count_as_changed_lines(session):
    """Deleting code is work; counting only additions would understate it."""
    touch(session, "a.py")

    ai, _ = split(session, [{"path": "a.py", "added": 0, "removed": 30}])

    assert ai == 30


def test_a_commit_without_line_counts_claims_nothing(session):
    """An older hook sends no stats; inventing zero-or-total would be a guess."""
    touch(session, "a.py")

    assert split(session, []) == (0, 0)


def test_a_malformed_entry_is_skipped_not_counted_as_zero(session):
    touch(session, "a.py")

    ai, other = split(
        session,
        [
            {"path": "a.py", "added": "many", "removed": 1},
            {"path": "b.py", "added": 7, "removed": 0},
        ],
    )

    assert ai == 0, "the unparseable row is dropped, not read as zero"
    assert other == 7


def test_the_share_starts_when_we_started_measuring(session):
    """A repository's earlier history was never seen and must not be counted.

    Counting it as human-written would report a flattering figure that really
    means "we were not here".
    """
    SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        sha="c1",
        observed_at=datetime(2026, 8, 5, tzinfo=UTC),
        lines_ai_assisted=80,
        lines_other=20,
    )

    result = detail.ai_line_share(SCOPE, str(session.tenant_id), REPO)

    assert result["ai_assisted_lines"] == 80
    assert result["other_lines"] == 20
    assert result["share"] == pytest.approx(0.8)
    assert result["since"] == datetime(2026, 8, 5, tzinfo=UTC)


def test_a_commit_seen_by_two_sessions_is_counted_once(session):
    """Two sessions open on one repository both observe the same commit."""
    other_session = Session.objects.create(
        tenant=session.tenant,
        session_id="s2",
        started_at=datetime(2026, 8, 1, tzinfo=UTC),
        last_seen_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    for owner in (session, other_session):
        SessionCommit.objects.create(
            tenant=session.tenant,
            session=owner,
            repo_key=REPO,
            sha="same-sha",
            observed_at=datetime(2026, 8, 5, tzinfo=UTC),
            lines_ai_assisted=50,
            lines_other=50,
        )

    result = detail.ai_line_share(SCOPE, str(session.tenant_id), REPO)

    assert result["total_lines"] == 100, "double counting would inflate both halves"
    assert result["commits"] == 1


def test_a_repository_we_have_never_seen_reports_no_share(session):
    """Not zero percent. Zero would be a claim; None is the truth."""
    result = detail.ai_line_share(SCOPE, str(session.tenant_id), "github.com/acme/unseen")

    assert result["share"] is None
    assert result["since"] is None


def test_a_pull_request_counts_only_its_own_linked_sessions(session):
    """The PR view goes through SessionPRLink, not the whole repository.

    A session working on another branch of the same repository must not land in
    this pull request's figure, or every PR would report the repo's total.
    """
    from datetime import timedelta

    from vcs.models import PullRequest, Repository, SessionPRLink

    repo = Repository.objects.create(tenant=session.tenant, repo_key=REPO)
    opened = datetime(2026, 8, 1, tzinfo=UTC)
    pr = PullRequest.objects.create(
        tenant=session.tenant,
        repository=repo,
        number=7,
        external_id="PR_node_7",
        head_branch="feat/x",
        base_branch="main",
        state="open",
        opened_at=opened,
    )

    # In the pull request.
    SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        sha="linked",
        observed_at=opened,
        lines_ai_assisted=30,
        lines_other=10,
    )
    SessionPRLink.objects.create(
        tenant=session.tenant,
        session=session,
        pull_request=pr,
        method="commit_sha",
        confidence=1.0,
        window_start=opened,
        window_end=opened + timedelta(hours=1),
    )

    # Same repository, different work, never linked.
    elsewhere = Session.objects.create(
        tenant=session.tenant,
        session_id="other",
        started_at=opened,
        last_seen_at=opened,
    )
    SessionCommit.objects.create(
        tenant=session.tenant,
        session=elsewhere,
        repo_key=REPO,
        sha="unlinked",
        observed_at=opened,
        lines_ai_assisted=999,
        lines_other=999,
    )

    result = detail.ai_line_share(SCOPE, str(session.tenant_id), REPO, pr_number=7)

    assert result["ai_assisted_lines"] == 30
    assert result["other_lines"] == 10
    assert result["commits"] == 1, "the unlinked commit belongs to the repo, not this PR"

    # The repository view still sees both.
    whole_repo = detail.ai_line_share(SCOPE, str(session.tenant_id), REPO)
    assert whole_repo["commits"] == 2


def test_a_hidden_local_repository_reports_no_share_to_a_member(session):
    """The line-attribution lookup is not the repository list's suppression --
    it is a second, independent door onto the same repo_key, and a member
    reaching it directly must not learn anything the list already refused."""
    local_repo = "rootcommit:143adf5d313281293723e485a303ca16ba6ac483"
    SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=local_repo,
        sha="c1",
        observed_at=datetime(2026, 8, 5, tzinfo=UTC),
        lines_ai_assisted=80,
        lines_other=20,
    )
    member_scope = Scope(policy=SCOPE.policy, role=Role.MEMBER)

    result = detail.ai_line_share(member_scope, str(session.tenant_id), local_repo)

    assert result["ai_assisted_lines"] == 0
    assert result["share"] is None


def test_a_hidden_local_repository_is_still_visible_to_an_admin(session):
    local_repo = "rootcommit:143adf5d313281293723e485a303ca16ba6ac483"
    SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=local_repo,
        sha="c1",
        observed_at=datetime(2026, 8, 5, tzinfo=UTC),
        lines_ai_assisted=80,
        lines_other=20,
    )

    result = detail.ai_line_share(SCOPE, str(session.tenant_id), local_repo)

    assert result["ai_assisted_lines"] == 80
