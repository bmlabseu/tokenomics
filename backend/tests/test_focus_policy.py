"""The FOCUS export answers to the data policy, like every other surface.

A FOCUS row is one day, one session, one model, one developer, and the
developer is named in Tags. That grain is the disclosure: even with the name
blanked, a per-session row identifies a person whenever a session has one
owner, which is always. So the export cannot be partially redacted into
compliance -- under a policy that forbids individual reporting it must not run
at all.

This was open: `focus/` consulted no policy whatsoever, so any member of a
TEAM_ONLY tenant could page out exactly the per-developer cost `/developers`
refuses to show, or write it to object storage as CSV.
"""

from __future__ import annotations

import pytest

from accounts.models import Role
from tenants.models import DataPolicy

pytestmark = pytest.mark.django_db


@pytest.fixture
def team_only(make_tenant, make_user, make_member):
    tenant = make_tenant(
        "works-council",
        reporting_granularity=DataPolicy.Granularity.TEAM_ONLY,
        min_group_size=5,
    )
    user = make_user("owner@works-council.example")
    make_member(user, tenant, Role.OWNER)
    return tenant, user


@pytest.fixture
def individual(make_tenant, make_user, make_member):
    tenant = make_tenant(
        "startup",
        reporting_granularity=DataPolicy.Granularity.INDIVIDUAL,
        min_group_size=1,
    )
    user = make_user("founder@startup.example")
    make_member(user, tenant, Role.OWNER)
    return tenant, user


def test_the_page_is_refused_under_team_only_even_for_an_owner(client, team_only):
    """Granularity is a ceiling: an owner does not get to raise it for themselves."""
    tenant, user = team_only
    client.force_login(user)

    response = client.get(f"/api/v1/orgs/{tenant.slug}/focus")

    assert response.status_code == 200
    body = response.json()
    assert body["suppressed"] is True
    assert body["reason"] == "individual_reporting_disabled"
    assert body["results"] == []
    assert body["count"] == 0


def test_the_refusal_still_carries_the_schema(client, team_only):
    """A consumer must be able to tell which dataset it was refused.

    An empty page with no explanation reads as "this organisation spent
    nothing", which is a different and misleading claim.
    """
    tenant, user = team_only
    client.force_login(user)

    body = client.get(f"/api/v1/orgs/{tenant.slug}/focus").json()

    assert body["focus_version"]
    assert body["schema"], "the column contract must travel even with no rows"


def test_the_export_is_refused_rather_than_written_empty(client, team_only):
    """A zero-row CSV in a bucket is indistinguishable from a month with no spend."""
    tenant, user = team_only
    client.force_login(user)

    response = client.post(
        f"/api/v1/orgs/{tenant.slug}/focus/export",
        data={"format": "csv"},
        content_type="application/json",
    )

    assert response.status_code == 403
    assert response.json()["reason"] == "individual_reporting_disabled"


@pytest.mark.parametrize("role", [Role.OWNER, Role.ADMIN, Role.TEAM_LEAD, Role.MEMBER])
def test_no_role_can_export_under_team_only(client, make_tenant, make_user, make_member, role):
    tenant = make_tenant(
        f"council-{role}",
        reporting_granularity=DataPolicy.Granularity.TEAM_ONLY,
        min_group_size=5,
    )
    user = make_user(f"{role}@council.example")
    make_member(user, tenant, role)
    client.force_login(user)

    assert client.get(f"/api/v1/orgs/{tenant.slug}/focus").json()["suppressed"] is True


def test_an_individual_tenant_still_gets_its_data(client, individual, monkeypatch):
    """The guard must not pass by refusing everyone.

    ClickHouse is stubbed because this asserts the policy decision, not the
    query.
    """
    from focus import queries

    monkeypatch.setattr(queries.FocusQuery, "count", lambda self, window: 3)
    monkeypatch.setattr(
        queries.FocusQuery, "page", lambda self, window, *, limit, offset: [{"BilledCost": 1}]
    )

    tenant, user = individual
    client.force_login(user)

    body = client.get(f"/api/v1/orgs/{tenant.slug}/focus").json()

    assert "suppressed" not in body or body.get("suppressed") is not True
    assert body["count"] == 3
    assert body["results"] == [{"BilledCost": 1}]
