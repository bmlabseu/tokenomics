"""`excluded_from_reporting`, honoured everywhere a person can be named.

The field has meant "retained in aggregate but never surfaced individually"
since the first migration, and until now exactly one place read it. Someone who
had exercised an objection right was still returned by name from `/developers`,
from a repository's contributor list, and from repository and pull request
detail.

Two behaviours, and which one applies depends on where the total comes from.

A response that only names people drops the row -- nothing in it is summed from
those rows, so nothing moves. A response whose totals are assembled from the
same rows as the names keeps the row and replaces the identity, because
dropping it would quietly reduce a repository's cost. That reduction is the
failure worth guarding against: it would make exercising a right change the
organisation's money, which is precisely what "retained in aggregate" rules out.

Suppression is in SQL in both cases. A named row that reached the web process
and was filtered there has already crossed the boundary invariant 8 draws.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from analytics import detail, queries
from tenants.models import Developer
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

EVENT_COLUMNS = harness.EVENT_COLUMNS
INTERVAL_COLUMNS = harness.INTERVAL_COLUMNS
REPO = harness.REPO
T0 = harness.T0

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

DAY = T0.date()


@pytest.fixture
def objector(db, tenant_a):
    return Developer.objects.create(
        tenant=tenant_a, display_name="Ada", excluded_from_reporting=True
    )


@pytest.fixture
def colleague(db, tenant_a):
    return Developer.objects.create(tenant=tenant_a, display_name="Grace")


# --- the lookup -------------------------------------------------------------


def test_only_objectors_are_listed(tenant_a, objector, colleague):
    assert queries.withheld_developer_ids(str(tenant_a.pk)) == [str(objector.pk)]


def test_the_list_is_empty_when_nobody_has_objected(tenant_a, colleague):
    """The empty case has to be safe: `has([], x)` is false, so nothing matches."""
    assert queries.withheld_developer_ids(str(tenant_a.pk)) == []


def test_one_tenants_objection_does_not_reach_another(tenant_a, tenant_b, objector):
    Developer.objects.create(tenant=tenant_b, display_name="Other", excluded_from_reporting=True)

    ids = queries.withheld_developer_ids(str(tenant_a.pk))

    assert ids == [str(objector.pk)]


# --- the SQL actually filters ----------------------------------------------


def seed(ch, tenant, developer, email, cost):
    """One request, on a session sitting in REPO.

    The interval is what puts the spend on a repository at all -- without it
    the ASOF join finds nothing and the repo-grain rollups stay empty, which
    would make the detail assertions below pass for the wrong reason.
    """
    session = f"s-{developer.pk}"
    ch.insert(
        "session_interval",
        [[str(tenant.pk), session, 0, REPO, "main", T0, T0 + timedelta(hours=2)]],
        INTERVAL_COLUMNS,
    )
    ch.insert(
        "event_raw",
        [
            ch.event(
                str(tenant.pk),
                session,
                T0 + timedelta(minutes=30),
                cost=cost,
                developer_id=str(developer.pk),
                user_email=email,
            )
        ],
        EVENT_COLUMNS,
    )


@pytest.fixture
def seeded(ch, tenant_a, objector, colleague):
    from analytics.tasks import rebuild

    seed(ch, tenant_a, objector, "ada@acme.example", 1000)
    seed(ch, tenant_a, colleague, "grace@acme.example", 2000)
    rebuild(ch.client, str(tenant_a.pk), DAY, DAY, database=ch.database)
    return tenant_a


def window_for(tenant):
    return queries.Window(tenant_id=str(tenant.pk), start=DAY, end=DAY)


def test_the_objector_is_absent_from_the_developer_list(ch, seeded, objector, colleague):
    rows = ch.rows(
        queries.DEVELOPER_SUMMARY,
        tenant_id=str(seeded.pk),
        start=DAY,
        end=DAY,
        limit=100,
        withheld=[str(objector.pk)],
    )

    assert [row["developer_id"] for row in rows] == [str(colleague.pk)]


def test_their_email_never_crosses_the_boundary(ch, seeded, objector):
    """Filtering in Python would mean the name had already arrived."""
    rows = ch.rows(
        queries.DEVELOPER_SUMMARY,
        tenant_id=str(seeded.pk),
        start=DAY,
        end=DAY,
        limit=100,
        withheld=[str(objector.pk)],
    )

    assert "ada@acme.example" not in str(rows)


def test_without_the_filter_they_would_have_been_named(ch, seeded, objector):
    """The test above only means something if the query can return them."""
    rows = ch.rows(
        queries.DEVELOPER_SUMMARY,
        tenant_id=str(seeded.pk),
        start=DAY,
        end=DAY,
        limit=100,
        withheld=[],
    )

    assert str(objector.pk) in [row["developer_id"] for row in rows]


def test_the_contributor_list_drops_them_too(ch, seeded, objector, colleague):
    rows = ch.rows(
        queries.REPOSITORY_CONTRIBUTORS,
        tenant_id=str(seeded.pk),
        start=DAY,
        end=DAY,
        limit=100,
        min_group=1,
        show_local=1,
        withheld=[str(objector.pk)],
    )

    assert str(objector.pk) not in [row["developer_id"] for row in rows]


# --- and the money stays --------------------------------------------------


def test_repository_detail_keeps_their_spend_and_loses_their_name(ch, seeded, objector, colleague):
    """The claim the anonymise-rather-than-drop branch exists for."""
    rows = ch.rows(
        detail._REPO_DETAIL,
        tenant_id=str(seeded.pk),
        start=DAY,
        end=DAY,
        repo_key=REPO,
        withheld=[str(objector.pk)],
    )

    by_id = {row["developer_id"]: row for row in rows}
    assert "__withheld__" in by_id, "their row must survive"
    assert str(objector.pk) not in by_id
    assert by_id["__withheld__"]["user_email"] == ""


def test_the_repository_total_is_unchanged_by_the_objection(ch, seeded, objector):
    """Exercising a right must not move the organisation's money.

    This is the failure that dropping the row would cause, and it would be
    silent -- a repository simply costing less than it did.
    """
    with_objection = ch.rows(
        detail._REPO_DETAIL,
        tenant_id=str(seeded.pk),
        start=DAY,
        end=DAY,
        repo_key=REPO,
        withheld=[str(objector.pk)],
    )
    without = ch.rows(
        detail._REPO_DETAIL,
        tenant_id=str(seeded.pk),
        start=DAY,
        end=DAY,
        repo_key=REPO,
        withheld=[],
    )

    total = sum(row["cost_usd_micros"] for row in with_objection)
    assert total == sum(row["cost_usd_micros"] for row in without)
    assert total == 3000


def test_two_objectors_collapse_onto_one_key_rather_than_two_rows(
    ch, tenant_a, objector, colleague
):
    """`__withheld__` is the aggregate, not a person, so it does not multiply."""
    from analytics.tasks import rebuild

    second = Developer.objects.create(
        tenant=tenant_a, display_name="Alan", excluded_from_reporting=True
    )
    seed(ch, tenant_a, objector, "ada@acme.example", 1000)
    seed(ch, tenant_a, second, "alan@acme.example", 500)
    rebuild(ch.client, str(tenant_a.pk), DAY, DAY, database=ch.database)

    rows = ch.rows(
        detail._REPO_DETAIL,
        tenant_id=str(tenant_a.pk),
        start=DAY,
        end=DAY,
        repo_key=REPO,
        withheld=[str(objector.pk), str(second.pk)],
    )

    withheld = [row for row in rows if row["developer_id"] == "__withheld__"]
    assert len({row["developer_id"] for row in rows}) == 1
    assert sum(row["cost_usd_micros"] for row in withheld) == 1500
