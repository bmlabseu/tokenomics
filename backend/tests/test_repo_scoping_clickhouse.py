"""What happens to the money when a repository is out of scope.

Refusing to record a repository is easy. Refusing to record it *without moving
someone's spend onto a colleague's pull request* is the part that needs a real
server, because it turns on an ASOF join: cost is placed on the session
timeline by taking the latest interval at or before each request.

That makes an omission the wrong answer. Say nothing when a developer switches
to their side project and the company repository's interval is still the
latest one at or before every request that follows -- so the side project's
spend is attributed to whatever they were working on before they left. The
`__unscoped__` interval exists to be that later row.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from analytics import queries
from analytics.tasks import rebuild
from attribution.buckets import UNSCOPED
from tests import test_analytics_clickhouse as harness

pytestmark = pytest.mark.clickhouse

EVENT_COLUMNS = harness.EVENT_COLUMNS
INTERVAL_COLUMNS = harness.INTERVAL_COLUMNS
LINK_COLUMNS = harness.LINK_COLUMNS
REPO = harness.REPO
T0 = harness.T0

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch
tenant = harness.tenant

DAY = T0.date()


@pytest.fixture
def switched(ch, tenant):
    """An hour on the company repo, then an hour somewhere out of scope."""
    switch = T0 + timedelta(hours=1)
    end = T0 + timedelta(hours=2)

    ch.insert(
        "session_interval",
        [
            [tenant, "s", 0, REPO, "feature/a", T0, switch],
            # No branch, no head SHA, no name -- there is nothing to record
            # about it except that it was not the company's.
            [tenant, "s", 1, UNSCOPED, "", switch, end],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        [[tenant, "s", 11, REPO, "branch", 0.9, T0, switch]],
        LINK_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s", T0 + timedelta(minutes=30), cost=1000),
            ch.event(tenant, "s", switch + timedelta(minutes=30), cost=2000),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)
    return tenant


def test_out_of_scope_spend_is_not_billed_to_the_company_repository(ch, switched):
    """The claim the whole design rests on."""
    rows = ch.rows(
        f"SELECT repo_key, sumMerge(cost_usd_derived_micros) AS cost "  # noqa: S608
        f"FROM {ch.database}.agg_repo_daily "
        "WHERE tenant_id = {tenant_id:String} GROUP BY repo_key",
        tenant_id=switched,
    )
    cost = {row["repo_key"]: row["cost"] for row in rows}

    assert cost[REPO] == 1000, "the company repo must keep only its own hour"
    assert cost[UNSCOPED] == 2000


def test_out_of_scope_spend_is_not_billed_to_the_pull_request(ch, switched):
    rows = ch.rows(
        queries.PR_COST_FOR_KEYS,
        tenant_id=switched,
        start=DAY,
        end=DAY,
        min_group=1,
        repo_keys=[REPO],
        pr_numbers=[11],
    )

    assert [row["cost_usd_micros"] for row in rows] == [1000]


def test_it_is_reported_as_unattributed_rather_than_quietly_dropped(ch, switched):
    """The honesty panel has to keep adding up, or the filter buys a lie.

    An organisation that turns this on is told what it now cannot see. The
    alternative -- a total that silently shrinks -- is the failure this
    codebase exists to avoid.
    """
    row = ch.rows(queries.COVERAGE, tenant_id=switched, start=DAY, end=DAY)[0]

    assert row["total"] == 3000
    assert row["unattributed"] == 2000
    assert row["exact"] + row["inferred_strong"] + row["inferred_weak"] == 1000


def test_the_marker_never_appears_in_a_list_of_repositories(ch, switched):
    """It is a bucket, not a repository, and an owner sees it no more than a member."""
    rows = ch.rows(
        queries.REPOSITORY_SUMMARY,
        tenant_id=switched,
        start=DAY,
        end=DAY,
        min_group=1,
        limit=50,
        show_local=1,
    )

    assert [row["repo_key"] for row in rows] == [REPO]


def test_a_whole_session_commit_link_still_does_not_reach_the_private_stretch(ch, tenant):
    """The worst case for the filter, and the reason repo_key is taken from the interval.

    A commit SHA is the strongest signal there is, so its rule windows on the
    whole session rather than on one interval -- a session that committed to a
    pull request worked on it, whenever inside that session the request landed.
    That window therefore covers the out-of-scope stretch too.

    What keeps it out is that `v_request_attributed` takes `repo_key` from the
    session interval whenever there is one, and only falls back to the link's
    repository when there is not. The out-of-scope requests carry
    `__unscoped__`, so they roll up under it and never join the pull request's
    own repository key.
    """
    switch = T0 + timedelta(hours=1)
    end = T0 + timedelta(hours=2)

    ch.insert(
        "session_interval",
        [
            [tenant, "s", 0, REPO, "feature/a", T0, switch],
            [tenant, "s", 1, UNSCOPED, "", switch, end],
        ],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "session_pr_link",
        # window_start/window_end are the session's bounds, not the interval's.
        [[tenant, "s", 11, REPO, "commit_sha", 1.0, T0, end]],
        LINK_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(tenant, "s", T0 + timedelta(minutes=30), cost=1000),
            ch.event(tenant, "s", switch + timedelta(minutes=30), cost=2000),
        ],
        EVENT_COLUMNS,
    )
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    rows = ch.rows(
        queries.PR_COST_FOR_KEYS,
        tenant_id=tenant,
        start=DAY,
        end=DAY,
        min_group=1,
        repo_keys=[REPO],
        pr_numbers=[11],
    )

    assert [row["cost_usd_micros"] for row in rows] == [1000]
