"""Deployment smoke tests.

Everything here is something a stranger hits in the first five minutes: the
probes an orchestrator uses to decide the container is alive, the routing table,
and the demo seed that decides whether the dashboards look broken or not.
"""

from __future__ import annotations

import datetime

import clickhouse_connect
import pytest
from django.conf import settings
from django.core.management import call_command
from django.urls import URLPattern, URLResolver, get_resolver, resolve, reverse
from django.urls.exceptions import Resolver404

from analytics import guard, queries
from tenants.models import Tenant
from tests import test_analytics_clickhouse as harness

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

DEPENDENCIES = {"postgres", "redis", "clickhouse"}

# Enough to build a concrete URL out of a route that declares parameters. The
# values only have to satisfy the converter, not mean anything.
SAMPLES = {
    "slug": "demo",
    "int": "1",
    "str": "x",
    "path": "x",
    "uuid": "1a1c9f4e-4b8b-4a4e-9f1e-0a2b3c4d5e6f",
    "": "x",
}


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_liveness_answers_without_touching_a_dependency(client):
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    # The exact string is common.version's own contract (test_version.py);
    # here it only matters that the probe carries one at all.
    assert isinstance(body["version"], str) and body["version"]


@pytest.mark.django_db
def test_readiness_reports_every_dependency_by_name(client):
    """A probe that reports "degraded" without saying which one is useless at 3am."""
    response = client.get("/api/v1/health/ready")

    assert response.status_code in (200, 503)
    body = response.json()
    assert set(body["checks"]) == DEPENDENCIES
    assert body["checks"]["postgres"]["ok"] is True
    assert (body["status"] == "ok") == (response.status_code == 200)


@pytest.mark.django_db
def test_readiness_fails_closed_when_a_dependency_is_gone(client, monkeypatch):
    monkeypatch.setattr(guard, "_clickhouse", _explode)

    response = client.get("/api/v1/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["checks"]["clickhouse"]["ok"] is False


def _explode():
    raise RuntimeError("clickhouse is down")


@pytest.mark.clickhouse
@pytest.mark.django_db
def test_readiness_is_green_against_the_real_dependencies(client, ch, ch_conn):
    guard._client = clickhouse_connect.get_client(**ch_conn, database=ch.database)
    try:
        response = client.get("/api/v1/health/ready")
    finally:
        guard._client = None

    assert response.status_code == 200
    assert all(check["ok"] for check in response.json()["checks"].values())


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def _routes(resolver, prefix: str = "") -> list[tuple[str, object]]:
    """Every concrete route in the tree, as (url, callback) pairs.

    Regex patterns are skipped rather than guessed at: a synthesised match for
    one would be testing the guess, not the routing table.
    """
    found = []
    for entry in resolver.url_patterns:
        route = getattr(entry.pattern, "_route", None)
        if route is None:
            continue
        if isinstance(entry, URLResolver):
            found.extend(_routes(entry, prefix + route))
        elif isinstance(entry, URLPattern):
            found.append((prefix + route, entry.callback))
    return found


def _fill(route: str) -> str | None:
    out = []
    for chunk in route.split("<"):
        if ">" not in chunk:
            out.append(chunk)
            continue
        parameter, rest = chunk.split(">", 1)
        converter = parameter.split(":")[0] if ":" in parameter else ""
        if converter not in SAMPLES:
            return None
        out.append(SAMPLES[converter] + rest)
    return "".join(out)


def test_every_url_in_the_root_conf_resolves():
    """A typo in a route is a 404 the first user finds, not a test failure."""
    routes = _routes(get_resolver())
    assert len(routes) > 20

    checked = 0
    for route, callback in routes:
        url = _fill(route)
        if url is None:
            continue
        try:
            match = resolve("/" + url)
        except Resolver404 as exc:
            raise AssertionError(f"route does not resolve: /{url}") from exc
        # Shadowing is the failure this catches: two patterns can both be valid
        # and the second unreachable, which no import-time check would notice.
        assert match.func is callback, f"/{url} is shadowed by an earlier pattern"
        checked += 1

    assert checked > 20


# Every route the SPA and the agent actually call. Reversing is not the same
# check as resolving: it catches a route renamed without its callers.
PUBLIC_ROUTES = {
    "health-live": ("/api/v1/health", {}),
    "health-ready": ("/api/v1/health/ready", {}),
    "schema": ("/api/v1/schema/", {}),
    "me": ("/api/v1/me", {}),
    "otlp-logs": ("/v1/logs", {}),
    "otlp-metrics": ("/v1/metrics", {}),
    "otlp-traces": ("/v1/traces", {}),
    "overview": ("/api/v1/orgs/demo/overview", {"tenant_slug": "demo"}),
    "developers": ("/api/v1/orgs/demo/developers", {"tenant_slug": "demo"}),
    "teams": ("/api/v1/orgs/demo/teams", {"tenant_slug": "demo"}),
    "pull-requests": ("/api/v1/orgs/demo/pull-requests", {"tenant_slug": "demo"}),
    "coverage": ("/api/v1/orgs/demo/coverage", {"tenant_slug": "demo"}),
    "focus": ("/api/v1/orgs/demo/focus", {"tenant_slug": "demo"}),
}


@pytest.mark.parametrize(("name", "expected"), sorted(PUBLIC_ROUTES.items()))
def test_public_route_keeps_its_url(name, expected):
    url, kwargs = expected

    assert reverse(name, kwargs=kwargs) == url
    assert resolve(url).url_name == name


# allauth is mounted for the social-login round trip only. Its own password
# login/signup views would sidestep the product's realm check and tenant
# provisioning, so they must not resolve -- an allauth upgrade that re-adds
# them through a wider include shows up here, not in a security review.
UNROUTED = ["/accounts/login/", "/accounts/signup/", "/accounts/password/reset/"]
SOCIAL = ["/accounts/google/login/callback/", "/accounts/microsoft/login/callback/"]


@pytest.mark.parametrize("url", UNROUTED)
def test_allauths_password_views_are_not_routed(url):
    with pytest.raises(Resolver404):
        resolve(url)


@pytest.mark.parametrize("url", SOCIAL)
def test_the_social_login_callbacks_stay_routed(url):
    assert resolve(url).url_name.endswith("_callback")


# ---------------------------------------------------------------------------
# The demo seed
# ---------------------------------------------------------------------------


@pytest.fixture
def demo_store(ch, ch_conn, monkeypatch):
    """Point both the writer and the guarded reader at the throwaway database."""
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(settings, "CLICKHOUSE_HOST", ch_conn["host"])
    monkeypatch.setattr(settings, "CLICKHOUSE_PORT", ch_conn["port"])
    monkeypatch.setattr(settings, "CLICKHOUSE_USER", ch_conn["username"])
    monkeypatch.setattr(settings, "CLICKHOUSE_PASSWORD", ch_conn["password"])
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


def _overview(tenant: Tenant) -> tuple[dict, list[dict]]:
    end = datetime.date.today()
    window = queries.Window(
        tenant_id=str(tenant.pk), start=end - datetime.timedelta(days=45), end=end
    )
    scope = queries.Scope(policy=tenant.policy, role="owner")
    return queries.coverage(window), queries.team_summary(window, scope)


@pytest.mark.clickhouse
@pytest.mark.django_db
def test_seed_demo_produces_a_non_zero_overview(demo_store):
    call_command("seed_demo", "--days", "10", "--force", verbosity=0)

    tenant = Tenant.objects.get(slug="demo")
    coverage, teams = _overview(tenant)

    assert coverage["total"] > 0
    assert sum(team["cost"]["value"] for team in teams) > 0
    # An empty dashboard and a dashboard showing one grade both read as broken;
    # the coverage banner has nothing to say unless the grades actually differ.
    assert coverage["exact"] > 0
    assert coverage["inferred_strong"] > 0
    assert coverage["unattributed"] > 0
    assert (
        coverage["exact"]
        + coverage["inferred_strong"]
        + coverage["inferred_weak"]
        + coverage["unattributed"]
        == coverage["total"]
    )


@pytest.mark.clickhouse
@pytest.mark.django_db
def test_seed_demo_is_idempotent(demo_store):
    call_command("seed_demo", "--days", "10", "--force", verbosity=0)
    tenant = Tenant.objects.get(slug="demo")
    first, _ = _overview(tenant)

    call_command("seed_demo", "--days", "10", "--force", verbosity=0)
    second, _ = _overview(tenant)

    # Re-running appends to an append-only store unless the seed clears first,
    # so a doubled total is the failure this is here to catch.
    assert second == first
    assert Tenant.objects.filter(slug="demo").count() == 1


@pytest.mark.django_db
def test_seed_demo_refuses_to_run_with_debug_off(settings):
    settings.DEBUG = False

    with pytest.raises(Exception, match="DEBUG is off"):
        call_command("seed_demo", verbosity=0)


# ---------------------------------------------------------------------------
# rollup_pr_daily's database default -- ultrareview found the fix in this
# branch (hardcoding "tokenomics" as the parameter's default) repeated the exact
# class of bug already documented for otlp_writer: a literal default that
# happens to match
# settings.CLICKHOUSE_DATABASE in every deployment tested, and silently
# targets the wrong database in any deployment where it does not, because
# rebuild()'s SQL templates format {db} into the query text itself rather than
# trusting the connected client's own default database.
# ---------------------------------------------------------------------------


@pytest.mark.clickhouse
@pytest.mark.django_db
def test_rollup_pr_daily_follows_settings_when_no_database_is_given(demo_store, settings):
    """Called with no arguments -- exactly how celery beat calls it -- must
    write into whatever CLICKHOUSE_DATABASE actually is, not a hardcoded name.

    Checking `processed == 1` alone is not enough to prove this: a real "tokenomics"
    database already exists on the shared ClickHouse server this suite runs
    against (other work in this repository migrates and writes to it), so a
    hardcoded-"tokenomics" bug and the fix both report success -- just against two
    different databases. The only assertion that actually discriminates is
    whether the rollup landed in the throwaway database this test controls.
    """
    import clickhouse_connect

    from analytics.tasks import rollup_pr_daily

    settings.CLICKHOUSE_DATABASE = demo_store.database
    tenant = Tenant.objects.create(slug="acme", name="Acme")

    import datetime

    # harness.T0 is a fixed historical date (2026-03-01), well outside a
    # 45-day trailing window measured from today -- this needs a timestamp the
    # rollup's own window will actually cover.
    recent = datetime.datetime.combine(datetime.date.today(), datetime.time(10, 0))
    demo_store.insert(
        "event_raw",
        [demo_store.event(str(tenant.pk), "s1", recent, cost=1000)],
        harness.EVENT_COLUMNS,
    )

    rollup_pr_daily(days=45)

    verify = clickhouse_connect.get_client(
        host=settings.CLICKHOUSE_HOST,
        port=settings.CLICKHOUSE_PORT,
        username=settings.CLICKHOUSE_USER,
        password=settings.CLICKHOUSE_PASSWORD,
        database=demo_store.database,
    )
    total = verify.query(
        f"SELECT sumMerge(cost_usd_derived_micros) AS c "  # noqa: S608
        f"FROM {demo_store.database}.agg_developer_daily "
        "WHERE tenant_id = {tenant_id:String}",
        parameters={"tenant_id": str(tenant.pk)},
    ).result_rows[0][0]

    assert total == 1000, "the rollup did not land in the database settings pointed at"


# ---------------------------------------------------------------------------
# Every other beat-scheduled mirror task carried the same "tokenomics" literal
# default that rollup_pr_daily had -- ultrareview found five more sites
# repeating the class of bug documented above (ingest, identity x2, vcs,
# attribution). Filtering by a tenant created fresh in this test, rather than
# asserting a bare row count, is what makes the assertion discriminate: the
# throwaway database already carries rows from other tests sharing this
# session-scoped `ch` fixture, so "count() >= 1" with no tenant filter would
# pass even if this test's own call silently landed in the real "tokenomics".
# ---------------------------------------------------------------------------


def _mirror_task_case(case: str, tenant, now):
    """Seed the minimum Postgres rows one mirror task needs, and return
    (bound_task_call, table_to_check) for it."""
    if case == "session_intervals":
        from ingest.models import Session, SessionInterval
        from ingest.tasks import mirror_session_intervals

        session = Session.objects.create(
            tenant=tenant,
            session_id="s1",
            started_at=now - datetime.timedelta(hours=1),
            last_seen_at=now,
        )
        SessionInterval.objects.create(
            tenant=tenant,
            session=session,
            seq=0,
            repo_key=harness.REPO,
            branch="main",
            valid_from=now - datetime.timedelta(hours=1),
            valid_to=None,
        )
        return mirror_session_intervals, "session_interval"

    if case == "accounts":
        from identity.models import Account
        from identity.resolution import ensure_account
        from identity.tasks import mirror_accounts

        ensure_account(tenant, kind=Account.Kind.EMAIL, value="dev@cfg.example")
        return mirror_accounts, "identity_account"

    if case == "enrollments":
        from identity import teams
        from identity.models import User
        from identity.tasks import mirror_enrollments
        from tenants.models import Team

        user = User.objects.create(tenant=tenant, primary_email="dev@cfg.example")
        team = Team.objects.create(tenant=tenant, external_id="platform", name="Platform")
        teams.enroll(user, team, valid_from=now - datetime.timedelta(days=1))
        return mirror_enrollments, "team_enrollment"

    if case == "pr_links":
        from ingest.models import Session, SessionCommit
        from vcs.matching import link_pull_request
        from vcs.models import PullRequest, Repository
        from vcs.tasks import mirror_pr_links

        session = Session.objects.create(
            tenant=tenant,
            session_id="s1",
            started_at=now - datetime.timedelta(hours=1),
            last_seen_at=now,
        )
        repository = Repository.objects.create(tenant=tenant, repo_key=harness.REPO)
        pr = PullRequest.objects.create(
            external_id="PR_cfg",
            tenant=tenant,
            repository=repository,
            number=1,
            head_branch="feature/a",
            base_branch="main",
            state=PullRequest.State.OPEN,
            opened_at=now - datetime.timedelta(days=1),
            commit_shas=["abc123"],
        )
        SessionCommit.objects.create(
            tenant=tenant,
            session=session,
            repo_key=harness.REPO,
            sha="abc123",
            observed_at=now - datetime.timedelta(hours=1),
        )
        assert link_pull_request(pr) == 1
        return mirror_pr_links, "session_pr_link"

    from attribution.tasks import mirror_attribution_runs
    from ingest.models import Session, SessionCommit
    from vcs.matching import link_pull_request
    from vcs.models import PullRequest, Repository

    session = Session.objects.create(
        tenant=tenant,
        session_id="s1",
        started_at=now - datetime.timedelta(hours=1),
        last_seen_at=now,
    )
    repository = Repository.objects.create(tenant=tenant, repo_key=harness.REPO)
    pr = PullRequest.objects.create(
        external_id="PR_cfg2",
        tenant=tenant,
        repository=repository,
        number=2,
        head_branch="feature/b",
        base_branch="main",
        state=PullRequest.State.OPEN,
        opened_at=now - datetime.timedelta(days=1),
        commit_shas=["def456"],
    )
    SessionCommit.objects.create(
        tenant=tenant,
        session=session,
        repo_key=harness.REPO,
        sha="def456",
        observed_at=now - datetime.timedelta(hours=1),
    )
    assert link_pull_request(pr) == 1
    return mirror_attribution_runs, "attribution_run"


@pytest.mark.clickhouse
@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    ["session_intervals", "accounts", "enrollments", "pr_links", "attribution_runs"],
)
def test_every_mirror_task_follows_settings_when_no_database_is_given(demo_store, settings, case):
    """Called with no `database` argument -- exactly how celery beat calls each
    of these -- every mirror task must write into whatever CLICKHOUSE_DATABASE
    actually is, not a hardcoded "tokenomics".
    """
    from django.utils import timezone as timezone_module

    settings.CLICKHOUSE_DATABASE = demo_store.database
    tenant = Tenant.objects.create(slug=f"cfg-{case}", name="Cfg")
    now = timezone_module.now()

    task, table = _mirror_task_case(case, tenant, now)
    assert task() >= 1

    rows = demo_store.rows(
        f"SELECT count() AS n FROM {demo_store.database}.{table} "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=str(tenant.pk),
    )
    assert rows[0]["n"] >= 1, "the mirror task did not land in the database settings pointed at"
