"""Shared fixtures."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model

from accounts.models import Membership, Role
from tenants.models import DataPolicy, Tenant


@pytest.fixture
def make_tenant(db):
    def _make(slug: str, **policy_kwargs) -> Tenant:
        tenant = Tenant.objects.create(slug=slug, name=slug.title())
        # The policy already exists -- a post_save signal guarantees it, so no
        # tenant can be born without one. Overrides are applied to that row.
        if policy_kwargs:
            DataPolicy.objects.filter(tenant=tenant).update(**policy_kwargs)
            tenant.refresh_from_db()
        return tenant

    return _make


@pytest.fixture
def make_user(db):
    def _make(email: str, password: str = "correct-horse-battery") -> object:
        return get_user_model().objects.create_user(email=email, password=password)

    return _make


@pytest.fixture
def make_member(db):
    def _make(user, tenant, role: str = Role.ADMIN) -> Membership:
        return Membership.objects.create(user=user, tenant=tenant, role=role)

    return _make


@pytest.fixture
def tenant_a(make_tenant):
    return make_tenant("acme")


@pytest.fixture
def tenant_b(make_tenant):
    return make_tenant("globex")


@pytest.fixture
def user_b(make_user, make_member, tenant_b):
    """A user with a membership in tenant B and none in tenant A."""
    user = make_user("intruder@globex.example")
    make_member(user, tenant_b, Role.OWNER)
    return user


@pytest.fixture(scope="session", autouse=True)
def _clickhouse_reachable():
    """Fail the session, not skip it, when ClickHouse is configured but down.

    CI has the same check as a workflow step; a host run had nothing, so
    `make up` forgotten meant a green run that tested none of the ClickHouse
    paths. Only the explicit opt-out below yields the old skip behaviour.
    """
    import os

    if os.environ.get("TOKENOMICS_TESTS_NO_CLICKHOUSE"):
        return
    import clickhouse_connect
    from django.conf import settings

    try:
        clickhouse_connect.get_client(
            host=settings.CLICKHOUSE_HOST,
            port=settings.CLICKHOUSE_PORT,
            username=settings.CLICKHOUSE_USER,
            password=settings.CLICKHOUSE_PASSWORD,
            database="default",
        ).command("SELECT 1")
    except Exception as exc:  # any failure here means "not reachable"
        pytest.exit(
            f"ClickHouse not reachable at {settings.CLICKHOUSE_HOST}:{settings.CLICKHOUSE_PORT} "
            f"({exc.__class__.__name__}). Run `make up`, or set TOKENOMICS_TESTS_NO_CLICKHOUSE=1 "
            "to run only the tests that do not need it.",
            returncode=2,
        )
