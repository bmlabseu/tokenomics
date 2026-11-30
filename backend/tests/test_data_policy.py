"""Reporting granularity is a ceiling; roles are a floor.

The claim under test: under a TEAM_ONLY policy, nobody -- including an owner --
can read per-developer rows through any endpoint.
"""

from __future__ import annotations

import pytest

from accounts.models import Role
from analytics.queries import Scope
from tenants.models import DataPolicy


def _scope(granularity, role, min_group=5) -> Scope:
    policy = DataPolicy(reporting_granularity=granularity, min_group_size=min_group)
    return Scope(policy=policy, role=role)


@pytest.mark.parametrize(
    "role", [Role.OWNER, Role.ADMIN, Role.TEAM_LEAD, Role.MEMBER, Role.BILLING]
)
def test_team_only_policy_denies_individuals_to_every_role(role):
    scope = _scope(DataPolicy.Granularity.TEAM_ONLY, role)
    assert scope.individuals_allowed is False
    # And the suppression floor still applies to whatever they can see.
    assert scope.min_group == 5


@pytest.mark.parametrize(
    "role,expected",
    [
        (Role.OWNER, True),
        (Role.ADMIN, True),
        (Role.TEAM_LEAD, True),
        (Role.MEMBER, False),
        (Role.BILLING, False),
    ],
)
def test_individual_policy_still_respects_role(role, expected):
    scope = _scope(DataPolicy.Granularity.INDIVIDUAL, role)
    assert scope.individuals_allowed is expected


def test_min_group_is_disabled_only_when_individuals_are_allowed():
    permitted = _scope(DataPolicy.Granularity.INDIVIDUAL, Role.OWNER)
    # 1 disables the HAVING clause without needing a second SQL statement.
    assert permitted.min_group == 1

    restricted = _scope(DataPolicy.Granularity.INDIVIDUAL, Role.BILLING)
    assert restricted.min_group == 5


def test_min_group_never_drops_below_one():
    """A misconfigured zero must not turn the HAVING clause into a no-op."""
    scope = _scope(DataPolicy.Granularity.TEAM_ONLY, Role.OWNER, min_group=0)
    assert scope.min_group == 1


@pytest.mark.django_db
def test_developer_endpoint_returns_a_policy_state_not_an_empty_list(
    client, make_tenant, make_user, make_member
):
    """An empty list reads as "no data" — a different and misleading claim."""
    tenant = make_tenant("acme", reporting_granularity=DataPolicy.Granularity.TEAM_ONLY)
    user = make_user("owner@acme.example")
    make_member(user, tenant, Role.OWNER)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/developers")

    assert response.status_code == 200
    body = response.json()
    assert body["suppressed"] is True
    assert body["reason"] == "individual_reporting_disabled"
    assert body["results"] == []


# ---------------------------------------------------------------------------
# Team scoping: which SQL a team_lead's request actually runs.
#
# Exercised here rather than against a real ClickHouse: developer_summary and
# team_summary route through TenantQuery, which targets the production-named
# database, not a test's throwaway one. test_rollups.py proves the SQL these
# two constants select is itself correct; this proves the *selection* is.
# ---------------------------------------------------------------------------


@pytest.fixture
def capture_query(monkeypatch):
    """Record the SQL and params TenantQuery.run was called with, return nothing real."""
    from analytics import queries as queries_module

    calls = []
    monkeypatch.setattr(
        queries_module.TenantQuery,
        "run",
        lambda self, sql, params=None: calls.append((sql, params)) or [],
    )
    return calls


def test_a_team_scoped_caller_runs_the_team_scoped_developer_query(capture_query):
    from analytics import queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id="platform")
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    queries.developer_summary(window, scope)

    sql, params = capture_query[0]
    assert sql is queries.DEVELOPER_SUMMARY_FOR_TEAM
    assert params["team_id"] == "platform"


def test_an_org_wide_caller_runs_the_org_wide_developer_query(capture_query):
    from analytics import queries

    scope = _scope(DataPolicy.Granularity.INDIVIDUAL, Role.OWNER, min_group=1)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    queries.developer_summary(window, scope)

    sql, params = capture_query[0]
    assert sql is queries.DEVELOPER_SUMMARY
    assert "team_id" not in params


def test_a_team_scoped_caller_runs_the_team_scoped_team_query(capture_query):
    from analytics import queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.TEAM_ONLY, min_group_size=5)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id="platform")
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    queries.team_summary(window, scope)

    sql, params = capture_query[0]
    assert sql is queries.TEAM_SUMMARY_FOR_TEAM
    assert params["team_id"] == "platform"


def test_an_org_wide_caller_runs_the_org_wide_team_query(capture_query):
    from analytics import queries

    scope = _scope(DataPolicy.Granularity.TEAM_ONLY, Role.OWNER)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    queries.team_summary(window, scope)

    sql, params = capture_query[0]
    assert sql is queries.TEAM_SUMMARY
    assert "team_id" not in params


# ---------------------------------------------------------------------------
# Membership.scoped_team_id: the guard against restricting the wrong roles.
# ---------------------------------------------------------------------------


@pytest.fixture
def a_team():
    """A team whose Postgres primary key and ClickHouse-facing id differ.

    Deliberately: scoped_team_id returning the primary key by mistake would
    still pass a test where the two happened to coincide, which is exactly how
    that bug shipped once already. pk and external_id must disagree here for
    the test to mean anything.
    """
    from tenants.models import Team

    return Team(pk=999, external_id="team-platform-ext")


def test_a_team_lead_with_a_team_is_scoped_by_its_external_id(a_team):
    """Not the Postgres primary key -- ClickHouse's team_id column is keyed by
    the team.id OTel resource attribute, which is what external_id matches."""
    from accounts.models import Membership

    membership = Membership(role=Role.TEAM_LEAD)
    membership.team = a_team

    assert membership.scoped_team_id == "team-platform-ext"
    assert membership.scoped_team_id != str(a_team.pk)


def test_a_team_lead_with_no_team_is_not_scoped():
    """An unassigned team_lead should see nothing narrower than the policy
    already restricts them to -- not silently become org-wide, and not 500."""
    from accounts.models import Membership

    membership = Membership(role=Role.TEAM_LEAD, team_id=None)
    assert membership.scoped_team_id is None


@pytest.mark.parametrize("role", [Role.OWNER, Role.ADMIN, Role.MEMBER, Role.BILLING])
def test_only_team_lead_is_ever_team_scoped(role, a_team):
    """A `team` FK happening to be set on any other role's membership must not
    quietly restrict an owner or admin to one team.

    Nothing at the database layer stops that FK from being set on the wrong
    role -- this is the one place that turns "a team is set" into "this
    membership is team-restricted", so it has to be the one making the check,
    not every call site re-deriving it.
    """
    from accounts.models import Membership

    membership = Membership(role=role)
    membership.team = a_team

    assert membership.scoped_team_id is None


# ---------------------------------------------------------------------------
# unresolved_team_lead: the gap ultrareview found.
#
# scoped_team_id returning None means two different things depending on role:
# for anyone else it means "not team-restricted, see everything the policy
# allows" -- the correct default. For a TEAM_LEAD it means their Membership.team
# is null (never assigned, or the team was deleted under them via
# on_delete=SET_NULL), and developer_summary/team_summary's
# `if scope.team_id: ... else: <org-wide>` branch was conflating the two,
# silently promoting an unassigned team_lead to an owner's view.
# ---------------------------------------------------------------------------


def test_an_unassigned_team_lead_is_flagged():
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id=None)

    assert scope.unresolved_team_lead is True


def test_an_assigned_team_lead_is_not_flagged():
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id="platform")

    assert scope.unresolved_team_lead is False


@pytest.mark.parametrize("role", [Role.OWNER, Role.ADMIN, Role.MEMBER, Role.BILLING])
def test_no_other_role_is_ever_flagged_for_having_no_team_id(role):
    """A missing team_id means "not team-restricted" for everyone but a
    team_lead -- an owner with no team assigned is just an owner."""
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=role, team_id=None)

    assert scope.unresolved_team_lead is False


def test_an_unassigned_team_lead_gets_nothing_not_the_organisation(capture_query):
    """The bug, proven at the query layer: no fallthrough to the org-wide SQL.

    capture_query would show a DEVELOPER_SUMMARY (org-wide) call if the guard
    were missing -- instead TenantQuery.run is never reached at all.
    """
    from analytics import queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id=None)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    developers = queries.developer_summary(window, scope)
    teams = queries.team_summary(window, scope)

    assert developers == []
    assert teams == []
    assert capture_query == [], "an unassigned team_lead must never reach TenantQuery.run"


# ---------------------------------------------------------------------------
# local_repos_allowed / repo_visible: a repository with no remote is someone's
# local checkout, not organisation work, and showing it in the shared
# repositories list on an org tenant publishes a fact about what an employee
# works on outside whatever the org actually tracks. Orthogonal to
# individuals_allowed: it is gated on role alone, independent of
# reporting_granularity, because a TEAM_ONLY tenant's owner is still allowed
# to know a local repo exists even though identity within it stays hidden.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", [Role.OWNER, Role.ADMIN])
def test_an_owner_or_admin_may_see_local_repositories(role):
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.TEAM_ONLY, min_group_size=5)
    scope = Scope(policy=policy, role=role)

    assert scope.local_repos_allowed is True


@pytest.mark.parametrize("role", [Role.TEAM_LEAD, Role.MEMBER, Role.BILLING])
def test_no_other_role_may_see_local_repositories(role):
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=role)

    assert scope.local_repos_allowed is False


def test_repo_visible_only_gates_a_rootcommit_key():
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.MEMBER)

    assert scope.repo_visible("github.com/acme/app") is True
    assert scope.repo_visible("rootcommit:abc123") is False


def test_an_owner_can_see_a_rootcommit_key():
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.OWNER)

    assert scope.repo_visible("rootcommit:abc123") is True


def test_repository_summary_passes_show_local_by_role(capture_query):
    """repository_summary() also calls model_mix(), a second TenantQuery.run
    with no show_local param of its own -- picking out the repo-summary call
    by its params rather than by position keeps this from silently checking
    the wrong call if that ordering ever changes."""
    from analytics import queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    queries.repository_summary(window, Scope(policy=policy, role=Role.MEMBER))
    member_params = next(params for _, params in capture_query if "show_local" in params)
    assert member_params["show_local"] == 0

    capture_query.clear()
    queries.repository_summary(window, Scope(policy=policy, role=Role.OWNER))
    owner_params = next(params for _, params in capture_query if "show_local" in params)
    assert owner_params["show_local"] == 1


# ---------------------------------------------------------------------------
# repository_summary / repository_detail / pull_request_detail: the surfaces
# ultrareview found still fell through to org-wide SQL under an INDIVIDUAL
# policy, because team scoping had only reached developer_summary/team_summary.
# ---------------------------------------------------------------------------


def test_repository_summary_runs_the_team_scoped_query_for_a_team_lead(capture_query):
    from analytics import queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id="platform")
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    queries.repository_summary(window, scope)

    sql, params = capture_query[0]
    assert sql is queries.REPOSITORY_SUMMARY_FOR_TEAM
    assert params["team_id"] == "platform"


def test_repository_summary_runs_the_org_wide_query_for_an_owner(capture_query):
    from analytics import queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.OWNER, team_id=None)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    queries.repository_summary(window, scope)

    sql, params = capture_query[0]
    assert sql is queries.REPOSITORY_SUMMARY
    assert "team_id" not in params


def test_repository_summary_refuses_an_unassigned_team_lead(capture_query):
    from analytics import queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id=None)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    result = queries.repository_summary(window, scope)

    assert result == []
    assert capture_query == []


def test_repository_detail_runs_the_team_scoped_query_for_a_team_lead(capture_query):
    from analytics import detail, queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id="platform")
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    detail.repository_detail(window, scope, "github.com/acme/app")

    sql, params = capture_query[0]
    assert sql is detail._REPO_DETAIL_FOR_TEAM
    assert params["team_id"] == "platform"


def test_repository_detail_refuses_an_unassigned_team_lead(capture_query):
    from analytics import detail, queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id=None)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    result = detail.repository_detail(window, scope, "github.com/acme/app")

    assert result["contributors"] == []
    assert capture_query == []


def test_pull_request_detail_runs_the_team_scoped_query_for_a_team_lead(capture_query):
    from analytics import detail, queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.TEAM_LEAD, team_id="platform")
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    detail.pull_request_detail(window, scope, "github.com/acme/app", 7)

    sql, params = capture_query[0]
    assert sql is detail._PR_DETAIL_FOR_TEAM
    assert params["team_id"] == "platform"


def test_pull_request_detail_runs_the_org_wide_query_for_an_owner(capture_query):
    from analytics import detail, queries

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.OWNER, team_id=None)
    window = queries.Window(tenant_id="1", start="2026-08-01", end="2026-08-01")

    detail.pull_request_detail(window, scope, "github.com/acme/app", 7)

    sql, params = capture_query[0]
    assert sql is detail._PR_DETAIL
    assert "team_id" not in params
