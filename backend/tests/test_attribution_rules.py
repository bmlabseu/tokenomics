"""The ladder as a rule set.

The refactor is behaviour-preserving only if the shipped default rules produce
exactly what the hardcoded ladder produced, so most of this file asserts on the
default set. The rest covers what configuration buys: reordering, regrading and
source transforms.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from attribution.conditions import RuleError, apply_transforms, evaluate, validate
from attribution.defaults import DEFAULT_RULES, ensure_default_ruleset
from attribution.models import (
    AttributionRule,
    AttributionRuleSet,
    AttributionRun,
    Grade,
    Immutable,
    build_ruleset,
)
from ingest.models import Session, SessionCommit, SessionFileTouch, SessionInterval
from vcs.matching import branch_aliases, find_by_branch, link_pull_request
from vcs.models import PullRequest, Repository, SessionPRLink

pytestmark = pytest.mark.django_db

REPO = "github.com/acme/app"


@pytest.fixture
def now():
    return timezone.now()


@pytest.fixture
def session(tenant_a, now):
    return Session.objects.create(
        tenant=tenant_a,
        session_id="sess-1",
        started_at=now - timedelta(hours=2),
        last_seen_at=now,
    )


@pytest.fixture
def repository(tenant_a):
    return Repository.objects.create(tenant=tenant_a, repo_key=REPO)


@pytest.fixture
def pull_request(tenant_a, repository, now):
    return PullRequest.objects.create(
        external_id="PR_fixture",
        tenant=tenant_a,
        repository=repository,
        number=42,
        head_branch="feature/a",
        base_branch="main",
        state=PullRequest.State.OPEN,
        opened_at=now - timedelta(days=1),
        commit_shas=["abc123"],
    )


def commit(session, now, sha="abc123"):
    return SessionCommit.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        sha=sha,
        observed_at=now - timedelta(hours=1),
    )


def interval(session, now, branch="feature/a", **kwargs):
    return SessionInterval.objects.create(
        tenant=session.tenant,
        session=session,
        seq=kwargs.pop("seq", 0),
        repo_key=kwargs.pop("repo_key", REPO),
        branch=branch,
        valid_from=kwargs.pop("valid_from", now - timedelta(hours=2)),
        valid_to=kwargs.pop("valid_to", now - timedelta(minutes=30)),
    )


def touch(session, now, path="src/app.py"):
    return SessionFileTouch.objects.create(
        tenant=session.tenant,
        session=session,
        repo_key=REPO,
        path=path,
        last_touched_at=now - timedelta(hours=1),
    )


# ---------------------------------------------------------------------------
# The default set is the old ladder
# ---------------------------------------------------------------------------


def test_default_ruleset_is_seeded_and_terminates_in_unallocated(tenant_a):
    ruleset = AttributionRuleSet.effective(tenant_a)

    rules = ruleset.ordered_rules()
    assert [rule.method for rule in rules[:-1]] == ["commit_sha", "branch", "file_overlap"]
    assert [rule.grade for rule in rules[:-1]] == [
        Grade.EXACT,
        Grade.INFERRED_STRONG,
        Grade.INFERRED_WEAK,
    ]
    assert rules[-1].is_terminal and rules[-1].bucket == "__unallocated__"


def test_the_strongest_rung_wins_and_the_session_is_linked_once(session, pull_request, now):
    commit(session, now)
    interval(session, now)
    touch(session, now)

    assert link_pull_request(pull_request, ["src/app.py"]) == 1

    link = SessionPRLink.objects.get()
    assert link.method == SessionPRLink.Method.COMMIT_SHA
    assert link.confidence == pytest.approx(1.0)
    # The commit rung attributes the whole session: the exploration that led to
    # the commit belongs to the PR too.
    assert link.window_start == session.started_at


def test_branch_rung_clamps_to_the_intersection(session, pull_request, now):
    interval(session, now, valid_from=now - timedelta(hours=3), valid_to=now - timedelta(hours=1))

    assert link_pull_request(pull_request) == 1

    link = SessionPRLink.objects.get()
    assert link.method == SessionPRLink.Method.BRANCH
    assert link.confidence == pytest.approx(0.9)
    assert link.window_start == now - timedelta(hours=3)
    assert link.window_end == now - timedelta(hours=1)


def test_file_overlap_is_the_last_rung(session, pull_request, now):
    touch(session, now)

    assert link_pull_request(pull_request, ["src/app.py"]) == 1
    link = SessionPRLink.objects.get()
    assert link.method == SessionPRLink.Method.FILE_OVERLAP
    assert link.confidence == pytest.approx(0.5)


def test_nothing_matched_writes_no_link(session, pull_request, now):
    interval(session, now, branch="unrelated")

    assert link_pull_request(pull_request, ["other.py"]) == 0
    assert not SessionPRLink.objects.exists()


def test_a_run_records_the_ruleset_version_that_produced_it(session, pull_request, now):
    commit(session, now)
    link_pull_request(pull_request)

    run = AttributionRun.objects.get()
    assert run.ruleset_version == AttributionRuleSet.effective(session.tenant).version
    assert run.links_written == 1


# ---------------------------------------------------------------------------
# Ordering and grades are configuration
# ---------------------------------------------------------------------------


def _reordered(tenant, order):
    by_method = {rule["method"]: rule for rule in DEFAULT_RULES}
    return build_ruleset(tenant, [by_method[method] for method in order])


def test_reordering_the_rules_changes_which_rung_wins(session, pull_request, now, tenant_a):
    commit(session, now)
    touch(session, now)
    ruleset = _reordered(tenant_a, ["file_overlap", "commit_sha", "branch"])

    link_pull_request(pull_request, ["src/app.py"], ruleset=ruleset)

    assert SessionPRLink.objects.get().method == SessionPRLink.Method.FILE_OVERLAP


def test_a_rule_declares_the_grade_it_emits(session, pull_request, now, tenant_a):
    touch(session, now)
    weak = dict(DEFAULT_RULES[2])
    ruleset = build_ruleset(tenant_a, [{**weak, "grade": Grade.EXACT}])

    link_pull_request(pull_request, ["src/app.py"], ruleset=ruleset)

    link = SessionPRLink.objects.get()
    assert link.method == SessionPRLink.Method.FILE_OVERLAP
    # Confidence now comes from configuration, not from a dict in Python.
    assert link.confidence == pytest.approx(1.0)


def test_a_new_version_leaves_the_old_one_alone(tenant_a):
    first = AttributionRuleSet.effective(tenant_a)
    second = first.derive([DEFAULT_RULES[0]], note="commit only")

    assert (first.version, second.version) == (1, 2)
    assert len(first.ordered_rules()) == 4
    assert len(second.ordered_rules()) == 2


def test_a_ruleset_cannot_be_edited_or_deleted(tenant_a):
    ruleset = AttributionRuleSet.effective(tenant_a)
    ruleset.note = "edited"
    with pytest.raises(Immutable):
        ruleset.save()
    with pytest.raises(Immutable):
        ruleset.delete()


def test_the_terminal_rule_cannot_be_deleted(tenant_a):
    terminal = AttributionRuleSet.effective(tenant_a).ordered_rules()[-1]
    with pytest.raises(Immutable):
        terminal.delete()


def test_the_terminal_rule_is_appended_even_if_omitted(tenant_a):
    ruleset = build_ruleset(tenant_a, [DEFAULT_RULES[0]])
    assert ruleset.ordered_rules()[-1].bucket == "__unallocated__"


# ---------------------------------------------------------------------------
# Transforms
# ---------------------------------------------------------------------------


def test_branch_normalisation_matches_a_fully_qualified_ref(session, pull_request, now):
    """The capability the hardcoded ladder lacked.

    A hook that recorded `refs/heads/feature/a` used to miss a PR whose head
    branch is `feature/a`, and the session fell to the weakest rung or to none.
    """
    interval(session, now, branch="refs/heads/feature/a")

    assert link_pull_request(pull_request) == 1
    assert SessionPRLink.objects.get().method == SessionPRLink.Method.BRANCH


def test_branch_aliases_cover_the_spellings_normalisation_collapses():
    assert set(branch_aliases("feature/a")) >= {
        "feature/a",
        "refs/heads/feature/a",
        "origin/feature/a",
    }


def test_split_transform_slices_a_monorepo_path():
    assert apply_transforms(("services/api/main.py",), [{"name": "split", "depth": 2}]) == (
        "services/api",
    )
    assert apply_transforms(("services/api/main.py",), [{"name": "split", "index": 0}]) == (
        "services",
    )
    assert apply_transforms(("a//b/", "c"), ["split"]) == ("a", "b", "c")


def test_lower_transform_applies_to_the_literal_too():
    node = {"op": "equals", "source": "branch", "value": "Main", "transform": ["lower"]}
    assert evaluate(node, {"branch": ("MAIN",)}, {})


def test_a_monorepo_rule_buckets_by_top_level_directory():
    node = {
        "op": "equals",
        "source": "path",
        "value": "services/api",
        "transform": [{"name": "split", "depth": 2}],
    }
    assert evaluate(node, {"path": ("services/api/main.py",)}, {})
    assert not evaluate(node, {"path": ("services/web/main.py",)}, {})


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        ("equals", "feature/a", True),
        ("equals", "feature/b", False),
        ("contains", "ature", True),
        ("begins_with", "feature/", True),
        ("ends_with", "/a", True),
        ("matches", r"^feature/[a-z]$", True),
        ("matches", r"^main$", False),
    ],
)
def test_leaf_operators(op, value, expected):
    node = {"op": op, "source": "branch", "value": value}
    assert evaluate(node, {"branch": ("feature/a",)}, {}) is expected


def test_group_operators():
    observed = {"branch": ("feature/a",), "repo_key": (REPO,)}
    on_branch = {"op": "equals", "source": "branch", "value": "feature/a"}
    on_main = {"op": "equals", "source": "branch", "value": "main"}

    assert evaluate({"op": "and", "of": [on_branch, {"op": "not", "of": [on_main]}]}, observed, {})
    assert evaluate({"op": "or", "of": [on_main, on_branch]}, observed, {})
    assert not evaluate({"op": "and", "of": [on_main, on_branch]}, observed, {})


def test_has_value_and_the_empty_terminal_condition():
    assert evaluate({"op": "has_value", "source": "session_id"}, {"session_id": ("s",)}, {})
    assert not evaluate({"op": "has_value", "source": "session_id"}, {}, {})
    assert evaluate({}, {}, {})


def test_comparison_against_a_target_source_is_a_set_intersection():
    node = {"op": "equals", "source": "commit_sha", "value": {"target": "commit_sha"}}
    assert evaluate(node, {"commit_sha": ("a", "b")}, {"commit_sha": ("b", "c")})
    assert not evaluate(node, {"commit_sha": ("a",)}, {"commit_sha": ("b", "c")})


@pytest.mark.parametrize(
    "node",
    [
        {"op": "nope", "source": "branch", "value": "x"},
        {"op": "equals", "source": "not_a_source", "value": "x"},
        {"op": "equals", "source": "branch", "value": "x", "transform": ["shout"]},
        {"op": "and", "of": []},
        {"op": "matches", "source": "branch", "value": "("},
        {"op": "matches", "source": "branch", "value": "a" * 600},
    ],
)
def test_invalid_conditions_are_refused_at_save_time(node):
    with pytest.raises(RuleError):
        validate(node)


def test_a_rule_with_a_bad_condition_never_reaches_the_database(tenant_a):
    with pytest.raises(RuleError):
        build_ruleset(
            tenant_a,
            [
                {
                    "name": "broken",
                    "observation": AttributionRule.Observation.INTERVAL,
                    "method": "branch",
                    "grade": Grade.INFERRED_STRONG,
                    "conditions": {"op": "equals", "source": "nope", "value": "x"},
                }
            ],
        )


def test_seeding_is_idempotent(tenant_a):
    first = ensure_default_ruleset(tenant_a)
    assert ensure_default_ruleset(tenant_a).pk == first.pk


def test_legacy_finders_still_expose_the_rungs(session, pull_request, now):
    interval(session, now)
    candidates = find_by_branch(pull_request)
    assert [candidate.method for candidate in candidates] == ["branch"]
