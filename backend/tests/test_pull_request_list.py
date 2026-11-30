"""The pull request list, driven from the repository rather than from spend.

The old list read `agg_pr_daily`, so a pull request only existed once cost had
been attributed to it. That made the most useful question unanswerable: which
pull requests did an agent *not* touch. These tests pin the new shape, and
particularly the difference between "no cost measured" and "cost suppressed" --
conflating them would let a privacy floor masquerade as an absence of AI.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from analytics import pull_requests
from analytics.queries import Scope, Window
from tenants.models import DataPolicy, Tenant
from vcs.models import PullRequest, Repository

pytestmark = pytest.mark.django_db

START, END = datetime(2026, 8, 1, tzinfo=UTC).date(), datetime(2026, 8, 31, tzinfo=UTC).date()


@pytest.fixture
def tenant(db):
    t = Tenant.objects.create(slug="acme", name="Acme")
    DataPolicy.objects.filter(tenant=t).update(
        reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1
    )
    return t


@pytest.fixture
def repo(tenant):
    return Repository.objects.create(tenant=tenant, repo_key="github.com/acme/app")


@pytest.fixture
def window(tenant):
    return Window(tenant_id=str(tenant.pk), start=START, end=END)


def scope_for(tenant, min_group=1, team_only=False):
    """min_group only bites under TEAM_ONLY: an INDIVIDUAL policy disables the
    floor entirely, which is the ceiling-vs-floor rule in Scope."""
    tenant.policy.min_group_size = min_group
    if team_only:
        tenant.policy.reporting_granularity = DataPolicy.Granularity.TEAM_ONLY
    return Scope(policy=tenant.policy, role="owner", team_id=None)


def make_pr(repo, number, *, opened, merged=None, marker=False, state="open"):
    return PullRequest.objects.create(
        external_id=f"PR_{number}",
        tenant=repo.tenant,
        repository=repo,
        number=number,
        title=f"PR {number}",
        head_branch=f"feat/{number}",
        base_branch="main",
        state=state,
        opened_at=opened,
        merged_at=merged,
        has_ai_marker=marker,
    )


@pytest.fixture
def no_cost(monkeypatch):
    monkeypatch.setattr(pull_requests.queries, "pr_cost_for_keys", lambda *a, **k: {})


def test_a_pull_request_with_no_agent_cost_is_still_listed(tenant, repo, window, no_cost):
    """The whole point: 'no AI was used here' is an answer."""
    make_pr(repo, 1, opened=datetime(2026, 8, 5, tzinfo=UTC))

    page = pull_requests.list_rows(window, scope_for(tenant))

    assert page["total"] == 1
    row = page["results"][0]
    assert row["ai"]["used"] is False
    assert row["cost"]["value"] is None
    # Not suppressed: nothing was hidden, nothing was measured.
    assert row["cost"]["suppressed"] is False


def test_the_commit_marker_alone_counts_as_ai_used(tenant, repo, window, no_cost):
    """An independent signal: the machine may never have reported telemetry."""
    make_pr(repo, 2, opened=datetime(2026, 8, 6, tzinfo=UTC), marker=True)

    row = pull_requests.list_rows(window, scope_for(tenant))["results"][0]

    assert row["ai"]["used"] is True
    assert row["ai"]["signals"] == ["commit_marker"]


def test_attributed_cost_counts_as_ai_used(tenant, repo, window, monkeypatch):
    make_pr(repo, 3, opened=datetime(2026, 8, 7, tzinfo=UTC))
    monkeypatch.setattr(
        pull_requests.queries,
        "pr_cost_for_keys",
        lambda *a, **k: {
            ("github.com/acme/app", 3): {
                "shown": True,
                "sessions": 2,
                "developers": 2,
                "cost_usd_micros": 4200,
                "cost_exact_micros": 4200,
                "cost_inferred_strong_micros": 0,
                "cost_inferred_weak_micros": 0,
                "input_tokens": 10,
                "output_tokens": 5,
                "last_activity": datetime(2026, 8, 7, tzinfo=UTC),
            }
        },
    )

    row = pull_requests.list_rows(window, scope_for(tenant))["results"][0]

    assert row["ai"]["signals"] == ["attributed_cost"]
    assert row["cost"]["value"] == 4200


def test_the_privacy_floor_hides_the_spend_not_the_pull_request(tenant, repo, window, monkeypatch):
    """The PR is already visible in the customer's own VCS; the spend is not."""
    make_pr(repo, 4, opened=datetime(2026, 8, 8, tzinfo=UTC))
    monkeypatch.setattr(
        pull_requests.queries,
        "pr_cost_for_keys",
        lambda *a, **k: {
            ("github.com/acme/app", 4): {
                # As ClickHouse returns it under the floor: figures already
                # zeroed server-side, only the flag travels.
                "shown": False,
                "sessions": 0,
                "developers": 0,
                "cost_usd_micros": 0,
                "cost_exact_micros": 0,
                "cost_inferred_strong_micros": 0,
                "cost_inferred_weak_micros": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "last_activity": datetime(2026, 8, 8, tzinfo=UTC),
            }
        },
    )

    scope = scope_for(tenant, min_group=5, team_only=True)
    row = pull_requests.list_rows(window, scope)["results"][0]

    assert row["pr_number"] == 4, "the row itself must survive"
    assert row["cost"]["suppressed"] is True
    assert row["cost"]["value"] is None


def test_a_long_running_pull_request_is_not_dropped(tenant, repo, window, no_cost):
    """Opened in March, merged in August: August's list must contain it."""
    make_pr(
        repo,
        5,
        opened=datetime(2026, 3, 1, tzinfo=UTC),
        merged=datetime(2026, 8, 20, tzinfo=UTC),
        state="merged",
    )

    assert pull_requests.list_rows(window, scope_for(tenant))["total"] == 1


def test_a_pull_request_closed_before_the_window_is_excluded(tenant, repo, window, no_cost):
    make_pr(
        repo,
        6,
        opened=datetime(2026, 1, 1, tzinfo=UTC),
        merged=datetime(2026, 2, 1, tzinfo=UTC),
        state="merged",
    )

    assert pull_requests.list_rows(window, scope_for(tenant))["total"] == 0


def test_repository_filter_and_paging(tenant, repo, window, no_cost):
    other = Repository.objects.create(tenant=tenant, repo_key="github.com/acme/other")
    for n in range(3):
        make_pr(repo, 10 + n, opened=datetime(2026, 8, 10, tzinfo=UTC))
    make_pr(other, 99, opened=datetime(2026, 8, 11, tzinfo=UTC))

    filtered = pull_requests.list_rows(window, scope_for(tenant), repo_key="github.com/acme/other")
    assert filtered["total"] == 1
    assert filtered["results"][0]["pr_number"] == 99

    paged = pull_requests.list_rows(window, scope_for(tenant), offset=1, limit=2)
    assert paged["total"] == 4
    assert len(paged["results"]) == 2


def test_another_tenants_pull_requests_are_invisible(tenant, repo, window, no_cost):
    other_tenant = Tenant.objects.create(slug="other", name="Other")
    other_repo = Repository.objects.create(tenant=other_tenant, repo_key="github.com/other/app")
    make_pr(other_repo, 1, opened=datetime(2026, 8, 5, tzinfo=UTC))

    assert pull_requests.list_rows(window, scope_for(tenant))["total"] == 0


def test_a_pull_request_the_provider_never_confirmed_is_not_listed(tenant, repo, window, no_cost):
    """A number and a repo key are two strings anyone can write.

    Without provenance a row from a seed script, an import or a bug is
    indistinguishable from a real pull request, and we would link a reviewer to
    a 404 while reporting it as real work.
    """
    unverified = make_pr(repo, 7, opened=datetime(2026, 8, 9, tzinfo=UTC))
    unverified.external_id = ""
    unverified.save(update_fields=["external_id"])

    assert pull_requests.list_rows(window, scope_for(tenant))["total"] == 0


def test_attribution_refuses_an_unverified_pull_request(tenant, repo):
    """Placing real money on an unconfirmed pull request would invent work."""
    from vcs.matching import UnverifiedPullRequest, link_pull_request

    pr = make_pr(repo, 8, opened=datetime(2026, 8, 9, tzinfo=UTC))
    pr.external_id = ""
    pr.save(update_fields=["external_id"])

    with pytest.raises(UnverifiedPullRequest):
        link_pull_request(pr)
