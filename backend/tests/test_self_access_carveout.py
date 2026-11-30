"""The GDPR self-access carve-out.

A member can always see what an organisation measures about *themselves*, even
when the reporting policy hides everyone else's individual rows. That is a
different axis from `individuals_allowed`, and it must never widen the role:
the carve-out returns exactly one bound id -- the login account's own Developer
edge -- and cannot be asked for anyone else's.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model

from accounts.models import Membership, Role
from identity.tasks import link_login_users
from tenants.models import Developer, DeveloperIdentity

pytestmark = pytest.mark.django_db


def test_link_login_users_wires_the_edge_by_email(make_tenant):
    tenant = make_tenant("acme")
    developer = Developer.objects.create(tenant=tenant, display_name="Dev")
    DeveloperIdentity.objects.create(
        tenant=tenant,
        developer=developer,
        kind=DeveloperIdentity.Kind.GIT_EMAIL,
        value="dev@acme.example",
    )
    login = get_user_model().objects.create_user("dev@acme.example")
    Membership.objects.create(user=login, tenant=tenant, role=Role.MEMBER)

    assert link_login_users() == 1
    login.refresh_from_db()
    assert login.developer_id == developer.pk


def test_link_login_users_never_crosses_tenants(make_tenant):
    tenant_a = make_tenant("acme")
    tenant_b = make_tenant("globex")
    developer_b = Developer.objects.create(tenant=tenant_b, display_name="B")
    DeveloperIdentity.objects.create(
        tenant=tenant_b,
        developer=developer_b,
        kind=DeveloperIdentity.Kind.GIT_EMAIL,
        value="dev@example.com",
    )
    login = get_user_model().objects.create_user("dev@example.com")
    Membership.objects.create(user=login, tenant=tenant_a, role=Role.MEMBER)

    assert link_login_users() == 0, "an email in another tenant must not link here"
    login.refresh_from_db()
    assert login.developer_id is None


def test_self_access_returns_exactly_the_caller_row(make_tenant, monkeypatch):
    """Under a team-only policy the only developer row is the caller's own."""
    from datetime import date

    from analytics import queries

    tenant = make_tenant(
        "acme",
        reporting_granularity=queries.DataPolicy.Granularity.TEAM_ONLY,
    )
    developer = Developer.objects.create(tenant=tenant, display_name="Me")
    scope = queries.Scope(
        policy=tenant.policy,
        role=Role.MEMBER,  # a role that cannot see individuals
        self_developer_id=str(developer.pk),
    )
    assert scope.individuals_allowed is False
    assert scope.self_access_allowed is True

    captured = {}

    class FakeTenantQuery:
        def __init__(self, tenant_id):
            captured["tenant_id"] = tenant_id

        def run(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params
            return [
                {
                    "developer_id": str(developer.pk),
                    "user_email": "me@acme.example",
                    "team_id": "",
                    "sessions": 1,
                    "requests": 2,
                    "cost_usd_micros": 1000,
                    "cost_subscription_micros": 0,
                    "cost_usd_vendor_micros": 900,
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cache_read_tokens": 0,
                }
            ]

    monkeypatch.setattr(queries, "TenantQuery", FakeTenantQuery)
    monkeypatch.setattr(queries, "attach_avatars", lambda tenant_id, people: None)

    rows = queries.developer_summary(
        queries.Window(tenant_id=str(tenant.pk), start=date(2026, 1, 1), end=date(2026, 1, 31)),
        scope,
    )
    assert rows, "the self row must be returned even under a team-only policy"
    assert captured["sql"] == queries.DEVELOPER_SUMMARY_SELF
    assert captured["params"]["self_developer_id"] == str(developer.pk)


def test_self_access_cannot_be_forged_for_another_developer(make_tenant, monkeypatch):
    """The id is chosen by the login edge, not by the caller.

    If self_developer_id were ever taken from a query parameter, a caller could
    read a colleague. The SQL contract pins it as a bound parameter that the
    query layer overwrites -- mirroring how TenantQuery always overwrites
    tenant_id.
    """
    from analytics import queries

    assert "{self_developer_id:String}" in queries.DEVELOPER_SUMMARY_SELF
    assert "self_developer_id =" not in queries.DEVELOPER_SUMMARY_SELF
