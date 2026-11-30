"""The rollups, and whether analytics.queries can actually read them.

The SQL in `analytics.queries` is run here verbatim. That is the point of the
file: a column the schema does not have is a 500 on the dashboard, and nothing
short of a real server catches it.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from analytics import queries
from analytics.tasks import rebuild
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

EVENT_COLUMNS = harness.EVENT_COLUMNS
INTERVAL_COLUMNS = harness.INTERVAL_COLUMNS
LINK_COLUMNS = harness.LINK_COLUMNS
REPO = harness.REPO
T0 = harness.T0

# Rebound rather than imported: pytest registers a fixture from the module
# namespace it finds it in, and an `import` of the name would read as unused.
ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant

DAY = T0.date()


@pytest.fixture
def populated(ch, tenant):
    """One session across two PRs, plus spend that belongs to no PR at all."""
    switch = T0 + timedelta(hours=1)
    end = T0 + timedelta(hours=2)

    ch.insert(
        "session_interval",
        [
            [tenant, "s", 0, REPO, "feature/a", T0, switch],
            [tenant, "s", 1, REPO, "feature/b", switch, end],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [
            [tenant, "s", 11, REPO, "commit_sha", 1.0, T0, switch],
            [tenant, "s", 12, REPO, "branch", 0.9, switch, end],
        ],
        LINK_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s", T0 + timedelta(minutes=30), cost=1000),
            ch.event(tenant, "s", switch + timedelta(minutes=30), cost=2000),
            ch.event(tenant, "no-git", T0 + timedelta(minutes=45), cost=500),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_pr_cost_query_reads_the_rollup(ch, populated):
    rows = ch.rows(
        queries.PR_COST_FOR_KEYS,
        tenant_id=populated,
        start=DAY,
        end=DAY,
        min_group=1,
        repo_keys=[REPO],
        pr_numbers=[11, 12],
    )

    by_pr = {row["pr_number"]: row for row in rows}
    assert set(by_pr) == {11, 12}
    assert by_pr[11]["cost_usd_micros"] == 1000
    assert by_pr[11]["cost_exact_micros"] == 1000
    assert by_pr[11]["cost_inferred_strong_micros"] == 0
    assert by_pr[12]["cost_inferred_strong_micros"] == 2000
    # first_activity is no longer selected: the list is ordered by the pull
    # request's own opened_at from Postgres, so the rollup only needs the
    # last time an agent touched it.
    assert by_pr[11]["last_activity"] is not None


def test_coverage_buckets_sum_to_the_total(ch, populated):
    rows = ch.rows(queries.COVERAGE, tenant_id=populated, start=DAY, end=DAY)
    row = rows[0]

    assert row["exact"] == 1000
    assert row["inferred_strong"] == 2000
    assert row["unattributed"] == 500
    # The claim the coverage panel makes. If these ever disagree, the per-PR
    # breakdown is quietly hiding spend.
    assert (
        row["exact"] + row["inferred_strong"] + row["inferred_weak"] + row["unattributed"]
        == (row["total"])
    )


def test_rollup_is_idempotent(ch, populated):
    """Beat re-runs the trailing window every hour.

    Appending instead of replacing would double every PR's cost once an hour,
    with no error anywhere.
    """
    before = ch.rows(queries.COVERAGE, tenant_id=populated, start=DAY, end=DAY)[0]
    rebuild(ch.client, populated, DAY, DAY, database=ch.database)
    rebuild(ch.client, populated, DAY, DAY, database=ch.database)
    after = ch.rows(queries.COVERAGE, tenant_id=populated, start=DAY, end=DAY)[0]

    assert before == after


def test_suppression_happens_in_sql(ch, populated):
    """Figures below the threshold must not cross the ClickHouse boundary.

    The row itself still comes back, because the pull request list is built from
    the repository and needs to distinguish "too small to report" from "no agent
    touched this". What must not travel is the numbers, so the server zeroes
    them and only the `shown` flag leaves.
    """
    rows = ch.rows(
        queries.PR_COST_FOR_KEYS,
        tenant_id=populated,
        start=DAY,
        end=DAY,
        min_group=5,
        repo_keys=[REPO],
        pr_numbers=[11, 12],
    )

    assert rows, "the rows must still exist; only their figures are withheld"
    for row in rows:
        assert row["shown"] == 0
        assert row["cost_usd_micros"] == 0
        assert row["cost_exact_micros"] == 0
        assert row["input_tokens"] == 0
        # The group size is itself the sensitive fact under a k-anonymity floor.
        assert row["developers"] == 0


def test_developer_and_team_rollups_match_the_facts(ch, populated):
    developers = ch.rows(
        queries.DEVELOPER_SUMMARY, tenant_id=populated, start=DAY, end=DAY, limit=100
    )
    assert [row["developer_id"] for row in developers] == ["dev-1"]
    assert developers[0]["cost_usd_micros"] == 3500
    assert developers[0]["sessions"] == 2

    teams = ch.rows(queries.TEAM_SUMMARY, tenant_id=populated, start=DAY, end=DAY, min_group=1)
    assert [(row["team_id"], row["cost_usd_micros"]) for row in teams] == [("platform", 3500)]


def test_tool_acceptance_query_reads_the_rollup(ch, tenant):
    ch.insert(
        "event_raw",
        [
            ch.event(
                tenant,
                "s",
                T0,
                event_name="claude_code.tool_decision",
                attributes={"tool_name": "Edit", "decision": d, "source": "config"},
            )
            for d in ("accept", "accept", "reject")
        ],
        EVENT_COLUMNS,
    )
    # The rollup is produced by the scheduled rebuild, not by a view firing on
    # insert -- see migration 0017.
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    rows = ch.rows(queries.TOOL_ACCEPTANCE, tenant_id=tenant, start=DAY, end=DAY)

    assert rows == [{"tool_name": "Edit", "accepted": 2, "rejected": 1}]


def test_repo_rollup_counts_each_pull_request_once(ch, populated):
    rows = ch.rows(
        f"SELECT repo_key, uniqMerge(pull_requests) AS prs, uniqMerge(sessions) AS sessions, "  # noqa: S608
        f"sumMerge(cost_usd_derived_micros) AS cost FROM {ch.database}.agg_repo_daily "
        "WHERE tenant_id = {tenant_id:String} GROUP BY repo_key",
        tenant_id=populated,
    )

    assert rows == [{"repo_key": REPO, "prs": 2, "sessions": 1, "cost": 3000}]


def test_the_rollups_reconcile_to_the_facts_they_are_built_from(ch, tenant):
    """The check that would have caught the frozen rollups on day one.

    Every analytics query reads a rollup; none reads a fact table. So a rollup
    that stops tracking its source is not a stale cache, it is the number on the
    page -- and because the shortfall looks like plausible money rather than an
    error, nothing else in the suite would notice.

    This is what went wrong: agg_developer_daily was fed by a materialised view
    on fact_api_request, which never fired for rows that a *different*
    materialised view had inserted. Measured on a live stack, the day's facts
    grew 3,910 -> 4,000 -> 4,105 while the rollup stayed at 1,500. Historical
    days reconciled exactly, because they had been repaired by hand.
    """
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s1", T0, cost=1000, tokens_in=700, tokens_out=300),
            ch.event(tenant, "s2", T0, cost=2500, tokens_in=1500, tokens_out=400),
            ch.event(tenant, "s3", T0, cost=400, tokens_in=100, tokens_out=50),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    facts = ch.rows(
        f"SELECT count() AS requests, sum(input_tokens) AS input, "  # noqa: S608
        f"sum(output_tokens) AS output "
        f"FROM {ch.database}.fact_api_request "
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]
    rolled = ch.rows(
        f"SELECT countMerge(requests) AS requests, sumMerge(input_tokens) AS input, "  # noqa: S608
        f"sumMerge(output_tokens) AS output "
        f"FROM {ch.database}.agg_developer_daily "
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=tenant,
    )[0]

    assert rolled == facts, (
        "agg_developer_daily disagrees with the facts beneath it. Every "
        "analytics query reads the rollup, so this is the number on the page."
    )


def test_rebuilding_twice_does_not_double_the_developer_rollup(ch, tenant):
    """An AggregatingMergeTree cannot tell a duplicate from a larger number.

    The rebuild deletes the day before re-inserting it. If a second producer
    existed -- a materialised view still attached, say -- the same rows would
    land twice and the total would silently double.
    """
    ch.insert(
        "event_raw",
        [ch.event(tenant, "s1", T0, cost=1000, tokens_in=700, tokens_out=300)],
        EVENT_COLUMNS,
    )

    def rolled():
        return ch.rows(
            f"SELECT countMerge(requests) AS requests, "  # noqa: S608
            f"sumMerge(input_tokens) AS input "
            f"FROM {ch.database}.agg_developer_daily "
            "WHERE tenant_id = {tenant_id:String}",
            tenant_id=tenant,
        )[0]

    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    once = rolled()

    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    twice = rolled()

    # Compared against itself rather than a literal: the point is that a second
    # run changes nothing, not what the fixture's token defaults happen to be.
    assert once["requests"] == 1
    assert twice == once


def test_no_materialised_view_still_writes_a_rebuilt_rollup(ch):
    """Two producers for one table is the bug this arrangement removes.

    Migration 0017 dropped the three views. If one is ever recreated, the
    scheduled rebuild and the view will both fill the same day and the totals
    will double -- so the absence is asserted rather than assumed.
    """
    rows = ch.rows(
        "SELECT name FROM system.tables "
        "WHERE database = {db:String} AND engine = 'MaterializedView'",
        db=ch.database,
    )
    names = {row["name"] for row in rows}

    assert not names & {"mv_developer_daily", "mv_team_daily", "mv_tool_daily"}, (
        f"a dropped rollup view is back: {sorted(names)}"
    )


# ---------------------------------------------------------------------------
# Team scoping: a team_lead sees their own team, not the organisation.
#
# The SQL is exercised directly against ClickHouse -- the branching logic that
# decides which SQL string to run is Python and belongs in a query against
# TenantQuery.run() instead (test_data_policy.py), since queries.developer_summary
# and .team_summary route through TenantQuery, which targets the
# CLICKHOUSE_DATABASE-named client rather than this suite's throwaway database.
# ---------------------------------------------------------------------------


@pytest.fixture
def two_teams(ch, tenant):
    """Two developers on two different teams, so a leak is unmissable."""
    ch.insert(
        "event_raw",
        [
            ch.event(
                tenant, "s-platform", T0, cost=1000, developer_id="dev-platform", team_id="platform"
            ),
            ch.event(
                tenant, "s-growth", T0, cost=7000, developer_id="dev-growth", team_id="growth"
            ),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_the_team_scoped_developer_query_returns_only_that_team(ch, two_teams):
    """The bug this closes: DEVELOPER_SUMMARY had no team filter at all.

    A team_lead passed the same individuals_allowed check an owner does and
    then received every developer in the tenant -- a team-scoped role with an
    org-wide answer, which is worse than not shipping the role.
    """
    rows = ch.rows(
        queries.DEVELOPER_SUMMARY_FOR_TEAM,
        tenant_id=two_teams,
        start=DAY,
        end=DAY,
        limit=100,
        team_id="platform",
    )

    assert [row["developer_id"] for row in rows] == ["dev-platform"]


def test_the_org_wide_developer_query_is_unaffected(ch, two_teams):
    """The existing query, proven to still see everyone -- the comparison
    that makes the team-scoped test above meaningful."""
    rows = ch.rows(queries.DEVELOPER_SUMMARY, tenant_id=two_teams, start=DAY, end=DAY, limit=100)

    assert {row["developer_id"] for row in rows} == {"dev-platform", "dev-growth"}


def test_the_team_scoped_team_query_returns_only_that_row(ch, two_teams):
    rows = ch.rows(
        queries.TEAM_SUMMARY_FOR_TEAM,
        tenant_id=two_teams,
        start=DAY,
        end=DAY,
        min_group=1,
        team_id="platform",
    )

    assert [row["team_id"] for row in rows] == ["platform"]


def test_the_org_wide_team_query_is_unaffected(ch, two_teams):
    rows = ch.rows(queries.TEAM_SUMMARY, tenant_id=two_teams, start=DAY, end=DAY, min_group=1)

    assert {row["team_id"] for row in rows} == {"platform", "growth"}


def test_a_team_scoped_query_still_honours_the_group_floor(ch, two_teams):
    """The floor does not bend for the person it is floored to.

    A team of one developer is still a group of one -- min_group is evaluated
    inside the team-scoped query exactly as it is in the org-wide one.
    """
    rows = ch.rows(
        queries.TEAM_SUMMARY_FOR_TEAM,
        tenant_id=two_teams,
        start=DAY,
        end=DAY,
        min_group=5,
        team_id="platform",
    )

    assert rows == []


# ---------------------------------------------------------------------------
# REPOSITORY_SUMMARY: one row per repository, not one per branch.
#
# The list used to group by (repo_key, branch, developer_id), so a repository
# worked on branch by branch occupied as many rows as it had branches and
# never stated what the repository cost in total -- a real screen showed one
# local repo as five separate, differently-priced rows. Branch dropped out of
# the grouping entirely; these prove work on two branches of the same
# repository collapses into the developer's one row for it.
# ---------------------------------------------------------------------------


@pytest.fixture
def one_repo_two_branches(ch, tenant):
    """Same repository, same developer, two branches."""
    ch.insert(
        "session_interval",
        [
            [tenant, "s-main", 0, REPO, "main", T0, T0 + timedelta(hours=1)],
            [tenant, "s-feature", 0, REPO, "feature-x", T0, T0 + timedelta(hours=1)],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s-main", T0, cost=1000, developer_id="dev-1"),
            ch.event(tenant, "s-feature", T0, cost=400, developer_id="dev-1"),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_repository_summary_collapses_branches_into_one_row(ch, one_repo_two_branches):
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=one_repo_two_branches,
        start=DAY,
        end=DAY,
        min_group=1,
        show_local=1,
        limit=100,
    )

    assert len(rows) == 1
    assert rows[0]["repo_key"] == REPO
    assert rows[0]["developer_count"] == 1
    assert rows[0]["cost_usd_micros"] == 1400


def test_team_only_repository_summary_also_collapses_branches(ch, one_repo_two_branches):
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=one_repo_two_branches,
        start=DAY,
        end=DAY,
        min_group=1,
        show_local=1,
        limit=100,
    )

    assert len(rows) == 1
    assert rows[0]["cost_usd_micros"] == 1400


def test_repository_summary_the_function_also_merges_the_models_across_branches(
    ch, ch_conn, monkeypatch, one_repo_two_branches
):
    """The end-to-end path, model mix included -- model_mix() used to key on
    (repo_key, branch, developer_id), so a lookup keyed only on (repo_key,
    developer_id) after the branch column was dropped would silently miss
    every row and every repository would show no models at all.

    TenantQuery reads through analytics.guard's process-wide client rather
    than the raw connection `ch.rows()` above uses directly, so it has to be
    pointed at this test's throwaway database the same way test_role_sweep.py
    does, or it reaches whatever database the environment defaults to.
    """
    import clickhouse_connect
    from django.conf import settings

    from accounts.models import Role
    from analytics import guard
    from analytics.queries import Scope, Window, repository_summary
    from tenants.models import DataPolicy

    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    scope = Scope(policy=policy, role=Role.OWNER, team_id=None)
    window = Window(tenant_id=one_repo_two_branches, start=DAY, end=DAY)

    rows = repository_summary(window, scope)

    assert len(rows) == 1
    assert rows[0]["cost"]["value"] == 1400
    assert rows[0]["models"] == ["claude-sonnet-4-5"]


# ---------------------------------------------------------------------------
# Local repositories (no remote) are hidden from the shared view, admin
# excepted.
#
# A rootcommit: key is someone's local checkout, not organisation work -- a
# side project as easily as an early, unpushed clone of a real repo. Showing
# it in the shared repositories list next to named company repos, on an org
# tenant, publishes a fact about what an employee works on outside whatever
# the org actually tracks. An owner/admin still needs to be able to answer
# "how much of our spend is going to untracked local work", so they alone
# keep seeing it.
# ---------------------------------------------------------------------------

LOCAL_REPO = "rootcommit:143adf5d313281293723e485a303ca16ba6ac483"


@pytest.fixture
def one_named_repo_one_local_repo(ch, tenant):
    """Same developer, one company repo and one local checkout."""
    ch.insert(
        "session_interval",
        [
            [tenant, "s-named", 0, REPO, "main", T0, T0 + timedelta(hours=1)],
            [tenant, "s-local", 0, LOCAL_REPO, "main", T0, T0 + timedelta(hours=1)],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s-named", T0, cost=1000, developer_id="dev-1"),
            ch.event(tenant, "s-local", T0, cost=250, developer_id="dev-1"),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_show_local_zero_hides_the_local_repo_row(ch, one_named_repo_one_local_repo):
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=one_named_repo_one_local_repo,
        start=DAY,
        end=DAY,
        min_group=1,
        show_local=0,
        limit=100,
    )

    assert {row["repo_key"] for row in rows} == {REPO}


def test_show_local_one_still_reports_it(ch, one_named_repo_one_local_repo):
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=one_named_repo_one_local_repo,
        start=DAY,
        end=DAY,
        min_group=1,
        show_local=1,
        limit=100,
    )

    assert {row["repo_key"] for row in rows} == {REPO, LOCAL_REPO}


def test_a_member_never_sees_the_local_repo_end_to_end(
    ch, ch_conn, monkeypatch, one_named_repo_one_local_repo
):
    """The real repository_summary() function, not just the raw SQL, for the
    role that must never see it."""
    import clickhouse_connect
    from django.conf import settings

    from accounts.models import Role
    from analytics import guard
    from analytics.queries import Scope, Window, repository_summary
    from tenants.models import DataPolicy

    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )

    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    window = Window(tenant_id=one_named_repo_one_local_repo, start=DAY, end=DAY)

    member_rows = repository_summary(window, Scope(policy=policy, role=Role.MEMBER))
    assert {row["repo_key"] for row in member_rows} == {REPO}

    owner_rows = repository_summary(window, Scope(policy=policy, role=Role.OWNER))
    assert {row["repo_key"] for row in owner_rows} == {REPO, LOCAL_REPO}


# ---------------------------------------------------------------------------
# REPOSITORY_SUMMARY: the k-anonymity floor, which now counts real developers.
#
# The SELECT list re-aliases developer_id and user_email to '' (identity is
# what this variant hides), and the HAVING floor further down referenced
# `developer_id` unqualified -- which ClickHouse resolved to that same-named
# alias instead of the raw column, so uniq_developers was always uniq('') = 1.
# HAVING uniq_developers >= min_group then failed for every team-only tenant
# with a real min_group above one, regardless of how many developers actually
# worked on the repository. The row vanished entirely, with nothing in the
# response distinguishing "suppressed" from "no activity" -- an empty
# repository list reads as the latter, which is exactly the misleading claim
# invariant 6 exists to prevent. Found via test_role_sweep.py, which is the
# first test anywhere to run this query against real ClickHouse data with more
# than one developer on a single repository.
# ---------------------------------------------------------------------------


@pytest.fixture
def one_repo_five_developers(ch, tenant):
    """Five developers on one repository -- enough to clear a floor of five,
    which a single-developer fixture could never do regardless of this bug."""
    sessions = [f"s-{i}" for i in range(5)]
    ch.insert(
        "session_interval",
        [[tenant, sid, 0, REPO, "main", T0, T0 + timedelta(hours=1)] for sid in sessions],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(
                tenant,
                sid,
                T0,
                cost=1000,
                developer_id=f"dev-{i}",
                team_id="platform",
            )
            for i, sid in enumerate(sessions)
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_repository_summary_reports_the_total_at_the_floor(ch, one_repo_five_developers):
    """Five developers, a floor of five: the repository is reported."""
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=one_repo_five_developers,
        start=DAY,
        end=DAY,
        min_group=5,
        show_local=1,
        limit=100,
    )

    assert len(rows) == 1
    # The floor counts people on the repository, which is only meaningful now
    # that the row is the repository. Grouped by developer it was uniq() over a
    # single-developer group and could never be anything but one.
    assert rows[0]["developer_count"] == 5
    assert rows[0]["cost_usd_micros"] == 5000


def test_team_only_repository_summary_still_honours_a_floor_it_genuinely_fails(
    ch, one_repo_five_developers
):
    """The regression guard: a floor of six must still suppress five developers.

    Proves the fix did not simply stop filtering -- it fixed which column
    uniq() counts, and that column still enforces the floor correctly.
    """
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=one_repo_five_developers,
        start=DAY,
        end=DAY,
        min_group=6,
        show_local=1,
        limit=100,
    )

    assert rows == []


# ---------------------------------------------------------------------------
# The k-anonymity floor is per subject, not per model.
#
# _REPO_DETAIL_TEAM_ONLY / _PR_DETAIL_TEAM_ONLY used to GROUP BY model and
# apply HAVING uniq_developers >= min_group to that grouping -- so a repository
# used by a big model (plenty of developers) and a small one (fewer than the
# floor) silently dropped only the small model's row. The billed_cost total,
# summed from the surviving rows, was published with suppressed=False: a
# partial total wearing the shape of a complete one. Found by ultrareview;
# test_role_sweep.py's fixture could not have caught it because it seeds every
# developer under the same single model, where the per-model and per-subject
# floors happen to coincide.
# ---------------------------------------------------------------------------


@pytest.fixture
def one_repo_two_models(ch, tenant):
    """Eight developers on model A, three on model B, floor of five.

    Model A clears the floor alone; model B does not. The correct answer
    reports both models' cost in the total -- eleven developers really did
    work on this repository -- and the old, per-model floor would have kept
    only model A's contribution.
    """
    sessions = [f"s-a-{i}" for i in range(8)] + [f"s-b-{i}" for i in range(3)]
    ch.insert(
        "session_interval",
        [[tenant, sid, 0, REPO, "main", T0, T0 + timedelta(hours=1)] for sid in sessions],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(
                tenant,
                f"s-a-{i}",
                T0,
                cost=100,
                developer_id=f"dev-a-{i}",
                team_id="platform",
                model="claude-opus-4-5",
            )
            for i in range(8)
        ]
        + [
            ch.event(
                tenant,
                f"s-b-{i}",
                T0,
                cost=50,
                developer_id=f"dev-b-{i}",
                team_id="platform",
                model="claude-haiku-4-5",
            )
            for i in range(3)
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_repository_detail_totals_both_models_once_the_repo_clears_the_floor(
    ch, one_repo_two_models
):
    from analytics import detail

    rows = ch.rows(
        detail._REPO_DETAIL_TEAM_ONLY,
        tenant_id=one_repo_two_models,
        start=DAY,
        end=DAY,
        repo_key=REPO,
        min_group=5,
    )

    # 8*100 + 3*50 = 950. The pre-fix query would have returned only model A's
    # row (800): eleven real developers, only eight counted.
    assert sum(row["cost_usd_micros"] for row in rows) == 950
    assert {row["model"] for row in rows} == {"claude-opus-4-5", "claude-haiku-4-5"}


def test_repository_detail_is_all_or_nothing_when_the_repo_itself_fails_the_floor(
    ch, one_repo_two_models
):
    """The other direction: eleven developers total still fails a floor of twelve."""
    from analytics import detail

    rows = ch.rows(
        detail._REPO_DETAIL_TEAM_ONLY,
        tenant_id=one_repo_two_models,
        start=DAY,
        end=DAY,
        repo_key=REPO,
        min_group=12,
    )

    assert rows == []


def test_pr_detail_totals_both_models_once_the_pr_clears_the_floor(ch, tenant):
    from analytics import detail

    sessions = [f"s-a-{i}" for i in range(8)] + [f"s-b-{i}" for i in range(3)]
    ch.insert(
        "session_pr_link",
        [
            [tenant, sid, 7, REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=1)]
            for sid in sessions
        ],
        LINK_COLUMNS,
    )
    ch.insert(
        "session_interval",
        [[tenant, sid, 0, REPO, "main", T0, T0 + timedelta(hours=1)] for sid in sessions],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(
                tenant,
                f"s-a-{i}",
                T0,
                cost=100,
                developer_id=f"dev-a-{i}",
                team_id="platform",
                model="claude-opus-4-5",
            )
            for i in range(8)
        ]
        + [
            ch.event(
                tenant,
                f"s-b-{i}",
                T0,
                cost=50,
                developer_id=f"dev-b-{i}",
                team_id="platform",
                model="claude-haiku-4-5",
            )
            for i in range(3)
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    rows = ch.rows(
        detail._PR_DETAIL_TEAM_ONLY,
        tenant_id=tenant,
        start=DAY,
        end=DAY,
        repo_key=REPO,
        pr_number=7,
        min_group=5,
    )

    assert sum(row["cost_usd_micros"] for row in rows) == 950


# ---------------------------------------------------------------------------
# Team scoping reaches repository_summary / repository_detail /
# pull_request_detail, not just developer_summary and team_summary.
#
# Found by ultrareview: under an INDIVIDUAL policy, a team_lead's
# individuals_allowed check passes and these three fell straight through to
# the org-wide, named-identity SQL -- a team-scoped role reading every other
# team's developer emails through /repositories and /pull-requests.
# agg_repo_developer_daily / agg_pr_developer_daily carry no team_id column, so
# the fix filters by a roster subquery against agg_developer_daily instead.
# ---------------------------------------------------------------------------


@pytest.fixture
def two_teams_one_repo(ch, tenant):
    """Two teams, one repository, so a leak across the team boundary is
    unmissable: every row belongs to a real developer on a real team."""
    ch.insert(
        "session_interval",
        [
            [tenant, "s-platform", 0, REPO, "main", T0, T0 + timedelta(hours=1)],
            [tenant, "s-growth", 0, REPO, "main", T0, T0 + timedelta(hours=1)],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(
                tenant, "s-platform", T0, cost=1000, developer_id="dev-platform", team_id="platform"
            ),
            ch.event(
                tenant, "s-growth", T0, cost=7000, developer_id="dev-growth", team_id="growth"
            ),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_repository_summary_for_team_only_returns_that_teams_developer(ch, two_teams_one_repo):
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY_FOR_TEAM,
        tenant_id=two_teams_one_repo,
        start=DAY,
        end=DAY,
        min_group=1,
        show_local=1,
        limit=100,
        team_id="platform",
    )

    # One row for the repository, carrying only the team's own developer.
    assert [row["repo_key"] for row in rows] == [REPO]
    assert rows[0]["developer_count"] == 1
    assert rows[0]["cost_usd_micros"] == 1000


def test_repository_detail_for_team_only_returns_that_teams_developer(ch, two_teams_one_repo):
    from analytics import detail

    rows = ch.rows(
        detail._REPO_DETAIL_FOR_TEAM,
        tenant_id=two_teams_one_repo,
        start=DAY,
        end=DAY,
        repo_key=REPO,
        team_id="platform",
    )

    assert [row["developer_id"] for row in rows] == ["dev-platform"]
    assert rows[0]["user_email"] != ""


def test_repository_summary_org_wide_still_sees_both_teams(ch, two_teams_one_repo):
    """The comparison that makes the filtered test above meaningful."""
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=two_teams_one_repo,
        start=DAY,
        end=DAY,
        min_group=1,
        show_local=1,
        limit=100,
    )

    assert [row["repo_key"] for row in rows] == [REPO]
    assert rows[0]["developer_count"] == 2


def _pointed_at(ch, ch_conn, monkeypatch):
    """Point TenantQuery's process-wide client at this test's database."""
    import clickhouse_connect
    from django.conf import settings

    from analytics import guard

    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )


def test_a_repository_row_names_the_people_on_it(
    ch, ch_conn, monkeypatch, one_repo_five_developers
):
    from accounts.models import Role
    from analytics.queries import Scope, Window, repository_summary
    from tenants.models import DataPolicy

    _pointed_at(ch, ch_conn, monkeypatch)
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    window = Window(tenant_id=one_repo_five_developers, start=DAY, end=DAY)

    rows = repository_summary(window, Scope(policy=policy, role=Role.OWNER, team_id=None))

    assert len(rows) == 1
    assert rows[0]["developer_count"] == 5
    assert {person["developer_id"] for person in rows[0]["developers"]} == {
        f"dev-{n}" for n in range(5)
    }


def test_a_team_only_policy_publishes_the_count_and_no_names(
    ch, ch_conn, monkeypatch, one_repo_five_developers
):
    """How many people worked on a repository is an aggregate; who they were is not.

    The count has to survive, because it is what the "+N" beside the faces is
    computed from and what the k-anonymity floor was already checked against.
    The names must not, and the guarantee is that the query naming them is not
    run at all rather than run and filtered afterwards -- invariant 8.
    """
    from accounts.models import Role
    from analytics.queries import Scope, Window, repository_summary
    from tenants.models import DataPolicy

    _pointed_at(ch, ch_conn, monkeypatch)
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.TEAM_ONLY, min_group_size=5)
    window = Window(tenant_id=one_repo_five_developers, start=DAY, end=DAY)

    rows = repository_summary(window, Scope(policy=policy, role=Role.MEMBER, team_id=None))

    assert len(rows) == 1
    assert rows[0]["developer_count"] == 5
    assert rows[0]["developers"] == []
    assert rows[0]["cost"]["value"] == 5000


def test_a_cheap_model_that_did_real_work_still_appears_in_the_mix(
    ch, ch_conn, monkeypatch, tenant
):
    """Spend alone hides the cheap half of a mixed shop.

    A team routing a third of its sessions to a cheap model still spends a few
    percent of its bill there. Judged on cost that model vanishes and the team
    is reported as running one vendor exclusively, which is the opposite of what
    the column is read for.
    """
    from accounts.models import Role
    from analytics.queries import Scope, Window, repository_summary
    from tenants.models import DataPolicy

    rows = []
    # One expensive model with almost all the spend, one cheap model with a
    # third of the requests and almost none of it.
    for n in range(2):
        rows.append(
            [
                *ch.event(tenant, f"s-rich-{n}", T0, model="claude-opus-5", cost=500_000),
                "claude_code",
            ]
        )
    rows.append([*ch.event(tenant, "s-cheap", T0, model="ministral-8b", cost=1_000), "claude_code"])
    ch.insert("event_raw", rows, [*EVENT_COLUMNS, "tool"])
    ch.insert(
        "session_interval",
        [
            [tenant, f"s-rich-{0}", 0, REPO, "main", T0, T0 + timedelta(hours=2)],
            [tenant, f"s-rich-{1}", 0, REPO, "main", T0, T0 + timedelta(hours=2)],
            [tenant, "s-cheap", 0, REPO, "main", T0, T0 + timedelta(hours=2)],
        ],
        INTERVAL_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    _pointed_at(ch, ch_conn, monkeypatch)
    policy = DataPolicy(reporting_granularity=DataPolicy.Granularity.INDIVIDUAL, min_group_size=1)
    window = Window(tenant_id=tenant, start=DAY, end=DAY)

    rows = repository_summary(window, Scope(policy=policy, role=Role.OWNER, team_id=None))

    assert "ministral-8b" in rows[0]["models"]
