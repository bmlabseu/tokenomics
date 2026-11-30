"""Every role, against a real ClickHouse, under TEAM_ONLY.

The sibling of test_tenant_isolation.py: that sweep proves a foreign tenant
gets nothing, this proves that inside the RIGHT tenant, a policy that forbids
individual reporting is enforced identically for every role -- owner included.
`Scope.individuals_allowed` is unit-tested against every role already
(test_data_policy.py); this is the end-to-end claim, against the real
endpoints and real seeded data, because a permission check that is correct in
isolation and wired to the wrong response field is a bug this file exists to
catch and that file cannot.

The concrete leaks this closed: KeyView had no role gate at all (any member
could rotate the fleet's ingest key -- fixed and tested in test_onboarding.py),
and repository/PR detail accepted `scope` and never read it, returning named
contributors to any member under a policy that /developers correctly refused
(fixed in analytics/detail.py; this file is the first end-to-end test of that
fix against real data).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import clickhouse_connect
import pytest
from django.conf import settings

from accounts.models import Role
from analytics import guard
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

REPO = "github.com/acme/leaky-repo"
PR_NUMBER = 42
LEAKY_EMAIL = "leaky-developer@acme.example"
# Ten days ago, not a pinned date: the raw event tables carry a 90-day TTL, so
# a fixed timestamp silently stops landing once the calendar moves past it.
T0 = datetime.combine(date.today() - timedelta(days=10), time(10, 0))
DAY = T0.date()

ROLES = [Role.OWNER, Role.ADMIN, Role.TEAM_LEAD, Role.MEMBER, Role.BILLING]


@pytest.fixture
def store(ch, ch_conn, monkeypatch):
    """Point the guarded ClickHouse reader at this test's throwaway database."""
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


@pytest.fixture
def leaky_tenant(store, make_tenant):
    """One tenant, one identifiable developer, one repo, one PR -- under
    TEAM_ONLY with a floor no single developer can clear."""
    from tenants.models import DataPolicy

    tenant = make_tenant(
        "acme",
        reporting_granularity=DataPolicy.Granularity.TEAM_ONLY,
        min_group_size=5,
    )

    # Every session below is linked to the same repo and PR, including the
    # four anonymous ones -- agg_repo_developer_daily's k-anonymity floor is
    # evaluated per repository, not per tenant, so if only "s1" were linked
    # here the repo-scoped query would still see one developer and suppress
    # the whole row regardless of how many other developers exist tenant-wide.
    sessions = ["s1", *(f"s-anon-{i}" for i in range(4))]
    store.insert(
        "session_pr_link",
        [
            [str(tenant.pk), sid, PR_NUMBER, REPO, "commit_sha", 1.0, T0, T0 + timedelta(hours=1)]
            for sid in sessions
        ],
        harness.LINK_COLUMNS,
    )
    store.insert(
        "session_interval",
        [[str(tenant.pk), sid, 0, REPO, "main", T0, T0 + timedelta(hours=1)] for sid in sessions],
        harness.INTERVAL_COLUMNS,
    )
    # Five developers, not one: min_group_size=5 means a single developer's
    # activity is suppressed in its entirety, floor and all -- that is correct,
    # but it would make every assertion below about "the total is still
    # visible, only identity is hidden" trivially true for the wrong reason.
    # Four anonymous colleagues clear the floor so the distinction is real.
    store.insert(
        "event_raw",
        [
            store.event(
                str(tenant.pk),
                "s1",
                T0 + timedelta(minutes=10),
                cost=5000,
                user_email=LEAKY_EMAIL,
                developer_id="leaky-dev",
                team_id="platform",
            ),
            *(
                store.event(
                    str(tenant.pk),
                    f"s-anon-{i}",
                    T0 + timedelta(minutes=10),
                    cost=100,
                    user_email=f"anon-{i}@acme.example",
                    developer_id=f"anon-dev-{i}",
                    team_id="platform",
                )
                for i in range(4)
            ),
        ],
        harness.EVENT_COLUMNS,
    )

    from analytics.tasks import rollup_pr_daily

    # rollup_pr_daily rebuilds a trailing window ending today, not ending T0 --
    # 45 days comfortably covers T0 regardless of when this suite runs.
    # database=store.database is required, not cosmetic: rebuild()'s SQL
    # templates format {db} into the query text itself, so without this every
    # DELETE/INSERT targets the hardcoded "tokenomics" database name in the string
    # regardless of which database the client connection defaults to.
    rollup_pr_daily(days=45, database=store.database)
    return tenant


@pytest.fixture
def logged_in_as(client, make_user, make_member, leaky_tenant):
    """One tenant and one seeded ClickHouse dataset, reused across every role.

    Recreating the tenant and its rollups per (role, endpoint) pair -- the
    original shape of this sweep -- made the file take minutes to run for
    sixty cheap HTTP GETs against identical underlying data. Login is the only
    part that varies per role, so it is the only part redone per role; the
    expensive fixture upstream runs once for the whole test function.

    The team_lead role is assigned a real Team whose external_id matches the
    "platform" team_id seeded into ClickHouse -- an *unassigned* team_lead is
    deliberately refused everything (see test_data_policy.py's
    unresolved_team_lead tests), which would make this sweep's team_lead cases
    indistinguishable from that different, already-covered behaviour.
    """
    from tenants.models import Team

    team, _ = Team.objects.get_or_create(
        tenant=leaky_tenant, external_id="platform", defaults={"name": "Platform"}
    )

    def _login(role: str):
        user = make_user(f"{role}@acme.example")
        membership = make_member(user, leaky_tenant, role)
        if role == Role.TEAM_LEAD:
            membership.team = team
            membership.save(update_fields=["team"])
        client.force_login(user)
        return client

    return _login


ENDPOINTS = [
    ("overview", "/api/v1/orgs/acme/overview"),
    ("developers", "/api/v1/orgs/acme/developers"),
    ("teams", "/api/v1/orgs/acme/teams"),
    ("repositories", "/api/v1/orgs/acme/repositories"),
    ("repository-detail", f"/api/v1/orgs/acme/repositories/{REPO}"),
    ("pull-requests", "/api/v1/orgs/acme/pull-requests"),
    ("pull-request-detail", f"/api/v1/orgs/acme/pull-requests/{PR_NUMBER}/{REPO}"),
    ("coverage", "/api/v1/orgs/acme/coverage"),
    ("tool-acceptance", "/api/v1/orgs/acme/tool-acceptance"),
    ("focus", "/api/v1/orgs/acme/focus"),
]


def test_no_role_can_read_the_named_developer_under_team_only(logged_in_as):
    """Every role, every endpoint that could carry per-developer data, one
    seeded tenant. A single failing combination fails the whole assertion with
    its name in the message, which is what matters for a sweep like this --
    sixty separate green checkmarks were not buying anything sixty assertions
    inside one do not.
    """
    leaks = []
    for role in ROLES:
        session = logged_in_as(role)
        for name, path in ENDPOINTS:
            body = session.get(path).text
            if LEAKY_EMAIL in body:
                leaks.append(f"{name} leaked {LEAKY_EMAIL} to role={role}")
            if "leaky-dev" in body:
                leaks.append(f"{name} leaked the developer id to role={role}")

    assert not leaks, "\n".join(leaks)


def test_developers_endpoint_states_suppression_explicitly_for_every_role(logged_in_as):
    for role in ROLES:
        body = logged_in_as(role).get("/api/v1/orgs/acme/developers").json()
        assert body["suppressed"] is True, f"role={role} was not suppressed"
        assert body["results"] == [], f"role={role} got results despite suppression"


def test_repository_detail_still_reports_the_cost_just_not_who(logged_in_as):
    """Suppressing identity must not suppress the number entirely.

    A team-only tenant still gets to know what a repository cost -- the
    contributor list is what disappears, not the whole page.
    """
    for role in ROLES:
        body = (
            logged_in_as(role)
            # Explicit window around T0, so the assertion does not depend on
            # the endpoint's default range.
            .get(
                f"/api/v1/orgs/acme/repositories/{REPO}"
                f"?start={DAY - timedelta(days=5)}&end={DAY + timedelta(days=5)}"
            )
            .json()
        )
        assert body["contributors"] == [], f"role={role} saw named contributors"
        # 5000 + 4*100: the named developer plus four anonymous colleagues, so
        # the floor is cleared and this is genuinely testing "identity hidden,
        # total visible" rather than "everything hidden, group too small".
        assert body["billed_cost"]["value"] == 5400, f"role={role} lost the total too"
