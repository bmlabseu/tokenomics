"""Cross-tenant isolation, swept over the entire URLconf.

This is the test that catches the class of bug that ends the company. It is
parametrised over every registered route that takes a `tenant_slug`, so a new
endpoint is covered the moment it is added to a URLconf -- nobody has to
remember to write a test for it.

The rule under test: a caller with no membership in a tenant must receive 404,
never 403. A 403 confirms the organisation exists, which turns the URL space
into a customer-name oracle.
"""

from __future__ import annotations

import pytest
from django.urls import URLPattern, URLResolver, get_resolver


def _tenant_scoped_routes() -> list[tuple[str, str]]:
    """Every concrete route whose pattern contains `tenant_slug`."""
    routes: list[tuple[str, str]] = []

    def walk(resolver, prefix: str = "") -> None:
        for entry in resolver.url_patterns:
            if isinstance(entry, URLResolver):
                walk(entry, prefix + str(entry.pattern))
            elif isinstance(entry, URLPattern):
                full = prefix + str(entry.pattern)
                if "tenant_slug" in full:
                    routes.append((entry.name or full, full))

    walk(get_resolver())
    return routes


ROUTES = _tenant_scoped_routes()


def _build_path(pattern: str, slug: str) -> str:
    path = pattern.replace("<slug:tenant_slug>", slug).replace("<tenant_slug>", slug)
    # Any remaining converter is a detail route; a syntactically valid
    # placeholder is enough, because authorisation is decided before lookup.
    for converter, sample in (("<int:", "1"), ("<slug:", "x"), ("<str:", "x")):
        while converter in path:
            head, _, rest = path.partition(converter)
            _, _, tail = rest.partition(">")
            path = f"{head}{sample}{tail}"
    return "/" + path.lstrip("/")


def test_urlconf_exposes_tenant_scoped_routes():
    """Guards the guard.

    If a refactor stops routes matching the sweep's discovery, every isolation
    test below would silently pass by testing nothing.
    """
    assert ROUTES, "No tenant-scoped routes discovered — the sweep is testing nothing"


@pytest.mark.parametrize("name,pattern", ROUTES, ids=[r[0] for r in ROUTES])
def test_foreign_tenant_returns_404(client, user_b, tenant_a, name, pattern):
    """Authenticated as tenant B, addressing tenant A."""
    client.force_login(user_b)
    response = client.get(_build_path(pattern, tenant_a.slug))

    assert response.status_code == 404, (
        f"{name} returned {response.status_code} for a foreign tenant. "
        "Every tenant-scoped route must 404 — a 403 leaks the tenant's existence."
    )


@pytest.mark.parametrize("name,pattern", ROUTES, ids=[r[0] for r in ROUTES])
def test_unauthenticated_is_never_ok(client, tenant_a, name, pattern):
    response = client.get(_build_path(pattern, tenant_a.slug))
    assert response.status_code in (401, 403, 404), (
        f"{name} returned {response.status_code} to an anonymous caller"
    )


def test_nonexistent_tenant_is_indistinguishable(client, user_b):
    """A tenant that does not exist and one the caller cannot see look identical."""
    client.force_login(user_b)
    missing = client.get("/api/v1/orgs/no-such-org-anywhere/coverage")
    assert missing.status_code == 404


@pytest.mark.django_db
def test_own_tenant_is_reachable(client, user_b, tenant_b, monkeypatch):
    """The sweep must not pass merely because everything 404s.

    Stubs the ClickHouse layer, since this asserts routing and authorisation,
    not query behaviour.
    """
    from analytics import queries

    monkeypatch.setattr(queries, "coverage", lambda window: {"total": 0})

    client.force_login(user_b)
    response = client.get(f"/api/v1/orgs/{tenant_b.slug}/coverage")
    assert response.status_code == 200
