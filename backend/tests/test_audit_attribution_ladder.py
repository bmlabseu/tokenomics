"""Audit: is the declarative rule engine the old hardcoded ladder?

Written adversarially. Each test is phrased so that it fails if the claim
"the refactor is behaviour-preserving" is false: same rung order, same method,
same confidence, same pre-PR lookback, same post-merge grace, same clamping.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from attribution.models import (
    DEFAULT_GRACE,
    DEFAULT_LOOKBACK,
    GRADE_CONFIDENCE,
    AttributionRuleSet,
    Grade,
)
from ingest.models import Session, SessionCommit, SessionFileTouch, SessionInterval
from vcs.matching import branch_aliases, link_pull_request
from vcs.models import PullRequest, Repository, SessionPRLink

pytestmark = pytest.mark.django_db

REPO = "github.com/acme/app"


@pytest.fixture
def now():
    return timezone.now()


@pytest.fixture
def repository(tenant_a):
    return Repository.objects.create(tenant=tenant_a, repo_key=REPO)


def make_pr(tenant, repository, opened_at, **kwargs):
    return PullRequest.objects.create(
        external_id="PR_fixture",
        tenant=tenant,
        repository=repository,
        number=kwargs.pop("number", 42),
        head_branch=kwargs.pop("head_branch", "feature/a"),
        base_branch="main",
        state=kwargs.pop("state", PullRequest.State.OPEN),
        opened_at=opened_at,
        commit_shas=kwargs.pop("commit_shas", ["abc123"]),
        **kwargs,
    )


def make_session(tenant, started_at, last_seen_at, session_id="sess-1"):
    return Session.objects.create(
        tenant=tenant,
        session_id=session_id,
        started_at=started_at,
        last_seen_at=last_seen_at,
    )


def make_interval(session, valid_from, valid_to, branch="feature/a", repo_key=REPO, seq=0):
    return SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=seq,
        repo_key=repo_key,
        branch=branch,
        valid_from=valid_from,
        valid_to=valid_to,
    )


# ---------------------------------------------------------------------------
# Grades are exactly the numbers the ladder emitted
# ---------------------------------------------------------------------------


def test_grade_confidence_equals_the_ladders_hardcoded_table():
    """`SessionPRLink.CONFIDENCE` is the pre-refactor table; it must still hold."""
    assert (
        GRADE_CONFIDENCE[Grade.EXACT] == SessionPRLink.CONFIDENCE[SessionPRLink.Method.COMMIT_SHA]
    )
    assert (
        GRADE_CONFIDENCE[Grade.INFERRED_STRONG]
        == SessionPRLink.CONFIDENCE[SessionPRLink.Method.BRANCH]
    )
    assert (
        GRADE_CONFIDENCE[Grade.INFERRED_WEAK]
        == SessionPRLink.CONFIDENCE[SessionPRLink.Method.FILE_OVERLAP]
    )


def test_every_default_rule_writes_the_confidence_its_method_had(tenant_a, repository, now):
    """One PR per rung; the persisted confidence must match the old table."""
    for number, (method, build) in enumerate(
        {
            SessionPRLink.Method.COMMIT_SHA: lambda s, pr: SessionCommit.objects.create(
                tenant=s.tenant, session=s, repo_key=REPO, sha="abc123", observed_at=now
            ),
            SessionPRLink.Method.BRANCH: lambda s, pr: make_interval(
                s, now - timedelta(hours=1), now
            ),
            SessionPRLink.Method.FILE_OVERLAP: lambda s, pr: SessionFileTouch.objects.create(
                tenant=s.tenant, session=s, repo_key=REPO, path="src/app.py", last_touched_at=now
            ),
        }.items()
    ):
        session = make_session(tenant_a, now - timedelta(hours=2), now, session_id=f"sess-{number}")
        pr = make_pr(
            tenant_a,
            repository,
            now - timedelta(days=1),
            number=100 + number,
            commit_shas=["abc123"] if method == SessionPRLink.Method.COMMIT_SHA else [],
        )
        build(session, pr)
        link_pull_request(pr, ["src/app.py"])

        link = SessionPRLink.objects.get(pull_request=pr, session=session)
        assert link.method == method
        assert link.confidence == pytest.approx(SessionPRLink.CONFIDENCE[method])


# ---------------------------------------------------------------------------
# Pre-PR lookback -- work starts before the PR exists
# ---------------------------------------------------------------------------


def test_work_before_the_pr_was_opened_is_still_attributed(tenant_a, repository, now):
    opened = now
    pr = make_pr(tenant_a, repository, opened)
    # Ten days before the PR existed, well inside the 14-day lookback.
    start = opened - timedelta(days=10)
    session = make_session(tenant_a, start, start + timedelta(hours=1))
    make_interval(session, start, start + timedelta(hours=1))

    assert link_pull_request(pr) == 1
    link = SessionPRLink.objects.get()
    assert link.method == SessionPRLink.Method.BRANCH
    assert link.window_start == start
    assert link.window_end == start + timedelta(hours=1)


def test_work_older_than_the_lookback_is_not_attributed(tenant_a, repository, now):
    opened = now
    pr = make_pr(tenant_a, repository, opened)
    start = opened - DEFAULT_LOOKBACK - timedelta(days=2)
    session = make_session(tenant_a, start, start + timedelta(hours=1))
    make_interval(session, start, start + timedelta(hours=1))

    assert link_pull_request(pr) == 0


def test_an_interval_straddling_the_lookback_edge_is_clamped_to_it(tenant_a, repository, now):
    opened = now
    pr = make_pr(tenant_a, repository, opened)
    edge = opened - DEFAULT_LOOKBACK
    session = make_session(tenant_a, edge - timedelta(days=1), edge + timedelta(hours=2))
    make_interval(session, edge - timedelta(days=1), edge + timedelta(hours=2))

    assert link_pull_request(pr) == 1
    link = SessionPRLink.objects.get()
    # Clamped to the window, not to the interval: the pre-lookback part is not
    # this PR's cost.
    assert link.window_start == edge
    assert link.window_end == edge + timedelta(hours=2)


def test_the_lookback_is_measured_from_opened_at_not_from_now(tenant_a, repository, now):
    """A PR opened long ago must not drag in work from the last fortnight."""
    opened = now - timedelta(days=60)
    pr = make_pr(
        tenant_a,
        repository,
        opened,
        state=PullRequest.State.MERGED,
        merged_at=opened + timedelta(days=1),
    )
    session = make_session(tenant_a, now - timedelta(hours=2), now)
    make_interval(session, now - timedelta(hours=2), now)

    assert link_pull_request(pr) == 0


# ---------------------------------------------------------------------------
# Post-merge grace -- a session already in flight when the branch dies
# ---------------------------------------------------------------------------


def test_a_session_inside_the_post_merge_grace_still_links(tenant_a, repository, now):
    merged = now - timedelta(hours=3)
    pr = make_pr(
        tenant_a,
        repository,
        merged - timedelta(days=1),
        state=PullRequest.State.MERGED,
        merged_at=merged,
    )
    session = make_session(tenant_a, merged - timedelta(minutes=10), merged + timedelta(minutes=20))
    make_interval(session, merged - timedelta(minutes=10), merged + timedelta(minutes=20))

    assert link_pull_request(pr) == 1
    assert SessionPRLink.objects.get().window_end == merged + timedelta(minutes=20)


def test_work_after_the_grace_expires_is_not_this_prs_cost(tenant_a, repository, now):
    merged = now - timedelta(days=1)
    pr = make_pr(
        tenant_a,
        repository,
        merged - timedelta(days=1),
        state=PullRequest.State.MERGED,
        merged_at=merged,
    )
    after = merged + DEFAULT_GRACE + timedelta(minutes=5)
    session = make_session(tenant_a, after, after + timedelta(hours=1))
    make_interval(session, after, after + timedelta(hours=1))

    assert link_pull_request(pr) == 0


def test_an_interval_running_past_the_grace_is_clamped_to_it(tenant_a, repository, now):
    merged = now - timedelta(days=1)
    pr = make_pr(
        tenant_a,
        repository,
        merged - timedelta(days=1),
        state=PullRequest.State.MERGED,
        merged_at=merged,
    )
    session = make_session(tenant_a, merged - timedelta(hours=1), merged + timedelta(hours=6))
    make_interval(session, merged - timedelta(hours=1), merged + timedelta(hours=6))

    assert link_pull_request(pr) == 1
    assert SessionPRLink.objects.get().window_end == merged + DEFAULT_GRACE


def test_an_interval_left_open_by_a_crashed_session_cannot_bill_unbounded_time(
    tenant_a, repository, now
):
    merged = now - timedelta(days=2)
    pr = make_pr(
        tenant_a,
        repository,
        merged - timedelta(days=1),
        state=PullRequest.State.MERGED,
        merged_at=merged,
    )
    session = make_session(tenant_a, merged - timedelta(hours=1), merged)
    make_interval(session, merged - timedelta(hours=1), None)

    assert link_pull_request(pr) == 1
    assert SessionPRLink.objects.get().window_end == merged + DEFAULT_GRACE


def test_a_closed_but_unmerged_pr_uses_closed_at_for_the_grace(tenant_a, repository, now):
    closed = now - timedelta(days=1)
    pr = make_pr(
        tenant_a,
        repository,
        closed - timedelta(days=1),
        state=PullRequest.State.CLOSED,
        closed_at=closed,
    )
    after = closed + DEFAULT_GRACE + timedelta(minutes=5)
    session = make_session(tenant_a, after, after + timedelta(hours=1))
    make_interval(session, after, after + timedelta(hours=1))

    assert link_pull_request(pr) == 0


# ---------------------------------------------------------------------------
# The branch spellings the ladder used to accept
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "recorded",
    [
        "feature/a",
        "refs/heads/feature/a",
        "origin/feature/a",
        "refs/remotes/origin/feature/a",
    ],
)
def test_every_alias_the_query_widens_to_also_matches_the_rule(tenant_a, repository, now, recorded):
    """`branch_aliases` and the rule's `normalize` must agree.

    The SQL widens to these spellings deliberately. If the condition then
    rejects one of them, the widening is a lie and that session silently drops
    out of the branch rung -- which the hardcoded ladder did not do.
    """
    assert recorded in branch_aliases("feature/a")

    pr = make_pr(tenant_a, repository, now - timedelta(days=1), commit_shas=[])
    session = make_session(tenant_a, now - timedelta(hours=2), now)
    make_interval(session, now - timedelta(hours=2), now, branch=recorded)

    assert link_pull_request(pr) == 1
    assert SessionPRLink.objects.get().method == SessionPRLink.Method.BRANCH


# ---------------------------------------------------------------------------
# First match wins, once per session
# ---------------------------------------------------------------------------


def test_a_session_matching_every_rung_is_linked_once_at_the_strongest(tenant_a, repository, now):
    pr = make_pr(tenant_a, repository, now - timedelta(days=1))
    session = make_session(tenant_a, now - timedelta(hours=2), now)
    SessionCommit.objects.create(
        tenant=tenant_a, session=session, repo_key=REPO, sha="abc123", observed_at=now
    )
    make_interval(session, now - timedelta(hours=2), now)
    SessionFileTouch.objects.create(
        tenant=tenant_a, session=session, repo_key=REPO, path="src/app.py", last_touched_at=now
    )

    assert link_pull_request(pr, ["src/app.py"]) == 1
    link = SessionPRLink.objects.get()
    assert link.method == SessionPRLink.Method.COMMIT_SHA
    # The commit rung attributes the whole session, not the observation slice.
    assert (link.window_start, link.window_end) == (session.started_at, session.last_seen_at)


def test_relinking_is_idempotent_and_does_not_accumulate(tenant_a, repository, now):
    pr = make_pr(tenant_a, repository, now - timedelta(days=1))
    session = make_session(tenant_a, now - timedelta(hours=2), now)
    make_interval(session, now - timedelta(hours=2), now)

    assert link_pull_request(pr) == 1
    assert link_pull_request(pr) == 1
    assert SessionPRLink.objects.count() == 1


def test_a_different_repo_never_matches_on_branch_name_alone(tenant_a, repository, now):
    pr = make_pr(tenant_a, repository, now - timedelta(days=1), commit_shas=[])
    session = make_session(tenant_a, now - timedelta(hours=2), now)
    make_interval(session, now - timedelta(hours=2), now, repo_key="github.com/acme/other")

    assert link_pull_request(pr) == 0


def test_the_ruleset_used_is_the_one_effective_when_the_pr_opened(tenant_a, repository, now):
    """Re-running a past period must reproduce the number that was reported."""
    original = AttributionRuleSet.effective(tenant_a, now - timedelta(days=1))
    original.derive(
        [
            {
                "name": "commit only",
                "observation": "commit",
                "method": "commit_sha",
                "grade": Grade.EXACT,
            }
        ],
        effective_from=now,
    )

    pr = make_pr(tenant_a, repository, now - timedelta(days=1), commit_shas=[])
    session = make_session(tenant_a, now - timedelta(hours=2), now)
    make_interval(session, now - timedelta(hours=2), now)

    # Under today's rules the branch rung is gone; under the PR's rules it is not.
    assert link_pull_request(pr) == 1
    assert SessionPRLink.objects.get().method == SessionPRLink.Method.BRANCH


# ---------------------------------------------------------------------------
# Branch switch mid-session -- the claim the product rests on
# ---------------------------------------------------------------------------


def test_a_session_that_switches_branches_bills_each_pr_for_its_own_slice(
    tenant_a, repository, now
):
    """Invariant 7. Twenty minutes on feature/x then two hours on feature/y:
    PR x gets twenty minutes, PR y gets two hours, neither gets both."""
    start = now - timedelta(hours=3)
    switch = start + timedelta(minutes=20)
    end = switch + timedelta(hours=2)

    session = make_session(tenant_a, start, end)
    make_interval(session, start, switch, branch="feature/x", seq=0)
    make_interval(session, switch, end, branch="feature/y", seq=1)

    pr_x = make_pr(tenant_a, repository, start, number=1, head_branch="feature/x", commit_shas=[])
    pr_y = make_pr(tenant_a, repository, start, number=2, head_branch="feature/y", commit_shas=[])

    assert link_pull_request(pr_x) == 1
    assert link_pull_request(pr_y) == 1

    link_x = SessionPRLink.objects.get(pull_request=pr_x)
    link_y = SessionPRLink.objects.get(pull_request=pr_y)

    assert (link_x.window_start, link_x.window_end) == (start, switch)
    assert (link_y.window_start, link_y.window_end) == (switch, end)
    assert link_x.window_end <= link_y.window_start, "the two slices overlap"
    assert link_x.method == link_y.method == SessionPRLink.Method.BRANCH


def test_relinking_after_a_later_interval_does_not_widen_the_earlier_slice(
    tenant_a, repository, now
):
    """A second interval on another branch must never grow the first PR's window."""
    start = now - timedelta(hours=3)
    switch = start + timedelta(minutes=20)
    session = make_session(tenant_a, start, start + timedelta(hours=3))
    make_interval(session, start, None, branch="feature/x", seq=0)
    pr_x = make_pr(tenant_a, repository, start, number=1, head_branch="feature/x", commit_shas=[])
    assert link_pull_request(pr_x) == 1
    open_window_end = SessionPRLink.objects.get(pull_request=pr_x).window_end

    # The developer switches branches; the open interval is closed at the switch.
    SessionInterval.objects.filter(session=session, seq=0).update(valid_to=switch)
    make_interval(session, switch, None, branch="feature/y", seq=1)

    assert link_pull_request(pr_x) == 1
    relinked = SessionPRLink.objects.get(pull_request=pr_x)
    assert relinked.window_end == switch
    assert relinked.window_end < open_window_end
