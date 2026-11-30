"""Audit: does a newly linked developer resolve now, or in ten minutes?

`otlp.enrich` negatively caches the developer lookup for `DEVELOPER_CACHE_TTL`.
`invalidate_developer` exists to clear it; these tests fail if the identity
resolution path does not call it.
"""

from __future__ import annotations

import pytest
from django.core.cache import cache

from identity.models import Account, Method, User
from identity.resolution import ensure_account, link, resolve, unlink
from otlp import enrich
from tenants.models import Developer, DeveloperIdentity

pytestmark = pytest.mark.django_db

EMAIL = "dev@acme.example"


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


def attributes(email: str = EMAIL) -> dict:
    return {"user.email": email}


def make_developer(tenant, email: str = EMAIL) -> Developer:
    """The writer-side row plus the spine-side person, as onboarding would."""
    developer = Developer.objects.create(tenant=tenant, display_name=email)
    DeveloperIdentity.objects.create(
        tenant=tenant,
        developer=developer,
        kind=DeveloperIdentity.Kind.ANTHROPIC_EMAIL,
        value=email,
    )
    return developer


def test_the_miss_really_is_cached_so_the_rest_of_this_file_means_something(tenant_a):
    """Control. Without an invalidation the writer stays stale for the TTL."""
    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == ""

    make_developer(tenant_a)

    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == ""
    assert enrich.DEVELOPER_CACHE_TTL >= 600


def test_linking_an_account_resolves_the_developer_immediately(tenant_a):
    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == ""
    developer = make_developer(tenant_a)
    user = User.objects.create(tenant=tenant_a, primary_email=EMAIL, developer=developer)

    account = ensure_account(tenant_a, kind=Account.Kind.EMAIL, value=EMAIL)
    link(account, user, Method.EXACT_EMAIL)

    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == str(developer.pk)


def test_the_ladder_itself_clears_the_cache(tenant_a):
    """`resolve` goes through `link`, so the whole ladder must be covered."""
    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == ""
    developer = make_developer(tenant_a)
    User.objects.create(tenant=tenant_a, primary_email=EMAIL, developer=developer)

    account = ensure_account(tenant_a, kind=Account.Kind.EMAIL, value=EMAIL)
    assert resolve(account) is not None

    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == str(developer.pk)


def test_an_account_keyed_on_the_anthropic_uuid_is_cleared_too(tenant_a):
    uuid = "b8f0c2de-0000-4000-8000-000000000001"
    attrs = {"user.account_uuid": uuid, "user.email": EMAIL}
    assert enrich.resolve_developer_id(str(tenant_a.pk), attrs) == ""

    developer = Developer.objects.create(tenant=tenant_a, display_name=EMAIL)
    DeveloperIdentity.objects.create(
        tenant=tenant_a,
        developer=developer,
        kind=DeveloperIdentity.Kind.ANTHROPIC_ACCOUNT,
        value=uuid,
    )
    user = User.objects.create(tenant=tenant_a, primary_email=EMAIL, developer=developer)

    account = ensure_account(tenant_a, kind=Account.Kind.ANTHROPIC_ACCOUNT, value=uuid)
    link(account, user, Method.MANUAL)

    assert enrich.resolve_developer_id(str(tenant_a.pk), attrs) == str(developer.pk)


def test_unlinking_does_not_leave_a_stale_positive_entry(tenant_a):
    developer = make_developer(tenant_a)
    user = User.objects.create(tenant=tenant_a, primary_email=EMAIL, developer=developer)
    account = ensure_account(tenant_a, kind=Account.Kind.EMAIL, value=EMAIL)
    link(account, user, Method.EXACT_EMAIL)

    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == str(developer.pk)

    DeveloperIdentity.objects.filter(tenant=tenant_a, value=EMAIL).delete()
    unlink(account)

    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == ""


def test_one_tenants_invalidation_does_not_touch_another(tenant_a, tenant_b):
    other = make_developer(tenant_b)
    assert enrich.resolve_developer_id(str(tenant_b.pk), attributes()) == str(other.pk)

    developer = make_developer(tenant_a)
    user = User.objects.create(tenant=tenant_a, primary_email=EMAIL, developer=developer)
    account = ensure_account(tenant_a, kind=Account.Kind.EMAIL, value=EMAIL)
    link(account, user, Method.EXACT_EMAIL)

    assert enrich.resolve_developer_id(str(tenant_a.pk), attributes()) == str(developer.pk)
    assert enrich.resolve_developer_id(str(tenant_b.pk), attributes()) == str(other.pk)
