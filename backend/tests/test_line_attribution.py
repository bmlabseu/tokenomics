"""Line-exact attribution, and the policy that gates it.

Two snapshots around a tool call isolate exactly the lines that tool changed,
because nothing else edits the file in between. Line numbers are not source, so
this stays inside the promise never to collect code -- but it is a finer record
of a person's work than anything else here, which is why it is opt-in and why a
team can decline it.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ingest.models import Session, SessionFileTouch, SessionLineEdit
from ingest.views import SessionContextView
from tenants.models import DataPolicy, Team, Tenant, line_attribution_allowed

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "hooks"))
import cc_context as hook

pytestmark = pytest.mark.django_db

REPO = "github.com/acme/app"


# --- the hook side --------------------------------------------------------


def test_the_delta_between_snapshots_is_the_agents_work():
    """Nothing else edits the file between the two, so the difference is the tool."""
    before = [[4, 6]]
    after = [[4, 6], [40, 44]]

    assert hook.agent_lines(before, after) == [[40, 44]]


def test_lines_a_human_already_changed_are_not_claimed():
    """Work in progress before the agent ran belongs to whoever did it."""
    assert hook.agent_lines([[10, 20]], [[10, 20]]) == []


def test_adjacent_lines_collapse_into_one_range():
    """The payload travels on every edit, so it stays compact."""
    assert hook.agent_lines([], [[5, 5], [6, 6], [7, 7]]) == [[5, 7]]


def test_a_hunk_header_with_no_count_is_a_single_line():
    """`@@ -1 +7 @@` means one line, not zero."""
    assert hook.HUNK.match("@@ -1 +7 @@").groups() == ("7", None)


# --- the policy -----------------------------------------------------------


@pytest.fixture
def tenant(db):
    t = Tenant.objects.create(slug="acme", name="Acme")
    # The policy row already exists -- a post_save signal on Tenant guarantees
    # it -- so this sets the value rather than inserting a second row.
    DataPolicy.objects.filter(tenant=t).update(collect_line_attribution=True)
    # .update() does not touch the cached related object, and every caller here
    # reads tenant.policy.
    t.refresh_from_db()
    return t


def test_an_organisation_must_opt_in(tenant):
    tenant.policy.collect_line_attribution = False
    tenant.policy.save(update_fields=["collect_line_attribution"])

    assert line_attribution_allowed(tenant, None) is False


def test_a_team_may_decline_what_the_organisation_allows(tenant):
    team = Team.objects.create(
        tenant=tenant, external_id="core", name="Core", collect_line_attribution=False
    )

    assert line_attribution_allowed(tenant, team) is False


def test_a_team_cannot_grant_what_the_organisation_withheld(tenant):
    """A policy that only ratchets one way is the one a works council accepts."""
    tenant.policy.collect_line_attribution = False
    tenant.policy.save(update_fields=["collect_line_attribution"])
    team = Team.objects.create(
        tenant=tenant, external_id="core", name="Core", collect_line_attribution=True
    )

    assert line_attribution_allowed(tenant, team) is False


def test_a_team_with_no_opinion_inherits(tenant):
    team = Team.objects.create(tenant=tenant, external_id="core", name="Core")

    assert line_attribution_allowed(tenant, team) is True


# --- attribution ----------------------------------------------------------


@pytest.fixture
def session(tenant):
    return Session.objects.create(
        tenant=tenant,
        session_id="s1",
        started_at=datetime(2026, 8, 1, tzinfo=UTC),
        last_seen_at=datetime(2026, 8, 1, tzinfo=UTC),
    )


def test_a_file_both_edited_splits_by_line(session):
    """The case per-file attribution gets wrong, and the reason this exists."""
    SessionFileTouch.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        last_touched_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    SessionLineEdit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        ranges=[[10, 14]],
        observed_at=datetime(2026, 8, 1, tzinfo=UTC),
    )

    ai, other = SessionContextView._split_lines(
        session,
        REPO,
        [{"path": "app.py", "added": 25, "removed": 0, "lines": [[10, 14], [60, 79]]}],
    )

    assert (ai, other) == (5, 20), "per-file attribution would have said 25 and 0"


def test_without_ranges_it_falls_back_to_the_whole_file(session):
    """Policy off means coarse, not wrong -- and never silently precise."""
    SessionFileTouch.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        last_touched_at=datetime(2026, 8, 1, tzinfo=UTC),
    )

    ai, other = SessionContextView._split_lines(
        session, REPO, [{"path": "app.py", "added": 25, "removed": 0, "lines": [[10, 14]]}]
    )

    assert (ai, other) == (25, 0)


def test_lines_outside_the_commit_are_not_counted(session):
    """An agent edit later reverted is not in the commit and is not attributed."""
    SessionLineEdit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        ranges=[[100, 200]],
        observed_at=datetime(2026, 8, 1, tzinfo=UTC),
    )

    ai, other = SessionContextView._split_lines(
        session, REPO, [{"path": "app.py", "added": 5, "removed": 0, "lines": [[10, 14]]}]
    )

    assert ai == 0
    assert other == 5


def test_path_hashing_actually_hashes(tmp_path, monkeypatch):
    """A privacy control that silently does nothing is worse than none at all.

    `extract_paths` once used `raw` as both its keyword argument and its loop
    variable, so every path was truthy by the time the hashed branch was tested
    and TOKENOMICS_HASH_PATHS uploaded plaintext paths for a year of tenants who had
    asked for the opposite.
    """
    monkeypatch.setenv("TOKENOMICS_HASH_PATHS", "1")
    monkeypatch.setenv("TOKENOMICS_PATH_SALT", "salt")
    (tmp_path / "secret_project.py").touch()
    payload = {"tool_input": {"file_path": str(tmp_path / "secret_project.py")}}

    reported = hook.extract_paths(payload, str(tmp_path))
    assert reported != ["secret_project.py"]
    assert reported == [hook._hash_path("secret_project.py", "salt")]

    # git still needs the real name, and that form must never be the reported one.
    assert hook.extract_paths(payload, str(tmp_path), raw=True) == ["secret_project.py"]


def test_a_deletion_heavy_commit_is_not_reported_as_human_work(session):
    """The denominator counts added lines, because the numerator only can.

    The hook reports new-side line numbers -- a deleted line has no new-side
    number to match against. Counting removals in the denominator therefore
    inflated it with lines the agent could never be credited for. A commit that
    removes 200 lines and adds 5, all five written by the agent, reported 2.4%
    AI-assisted instead of 100%.
    """
    SessionLineEdit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        ranges=[[1, 5]],
        observed_at=datetime(2026, 8, 1, tzinfo=UTC),
    )

    ai, other = SessionContextView._split_lines(
        session,
        REPO,
        [{"path": "app.py", "added": 5, "removed": 200, "lines": [[1, 5]]}],
    )

    assert (ai, other) == (5, 0)


def test_turning_on_line_attribution_cannot_lower_the_percentage(session):
    """The precise and coarse paths must agree on the share, if not the counts.

    They did not. The coarse branch credited added + removed for a file the
    agent touched, while the precise branch drew its numerator from new-side
    line numbers and its denominator from added + removed -- so a deletion
    inflated the denominator and could never reach the numerator. Enabling
    precision made a tenant's AI share fall as a pure artefact.

    Precision may legitimately change the counts. It must not move the share
    for work that was entirely the agent's.
    """
    commit = [{"path": "app.py", "added": 40, "removed": 120, "lines": [[1, 40]]}]

    SessionFileTouch.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        last_touched_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    coarse_ai, coarse_other = SessionContextView._split_lines(session, REPO, commit)

    SessionLineEdit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        ranges=[[1, 40]],
        observed_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    exact_ai, exact_other = SessionContextView._split_lines(session, REPO, commit)

    assert coarse_ai / (coarse_ai + coarse_other) == 1.0
    assert exact_ai / (exact_ai + exact_other) == 1.0, (
        "the agent wrote all of it either way; precision moved the share"
    )


def test_the_precise_denominator_comes_from_the_commits_own_lines(session):
    """Numerator and denominator must be drawn from the same set.

    Any other pairing produces a share that is wrong in a fixed direction, and
    a share that is wrong in a fixed direction is worse than no share at all.
    """
    SessionLineEdit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path="app.py",
        ranges=[[1, 5]],
        observed_at=datetime(2026, 8, 1, tzinfo=UTC),
    )

    # Ten lines changed by the commit; the agent had a hand in five of them.
    ai, other = SessionContextView._split_lines(
        session,
        REPO,
        [{"path": "app.py", "added": 10, "removed": 400, "lines": [[1, 10]]}],
    )

    assert (ai, other) == (5, 5), "the 400 removals must not enter the denominator alone"
