"""The connectors REST surface: list/connect/probe/delete, and reconciliation.

The provider under test is a stub registered into `connectors.base`'s registry
the same way `test_connector_sync_generic.py` does -- nothing here talks to a
real vendor. What is under test is the view layer: who may call what, that a
rejected or exploding probe stores nothing, and that a secret never survives
into a response or an error message.
"""

from __future__ import annotations

from datetime import date

import pytest

from accounts.models import Role
from connectors import base
from connectors.base import Capability, ProbeResult, UsageProvider
from connectors.generic import ConnectorConnection, ProviderDay

pytestmark = pytest.mark.django_db

STUB_KEY = "test_stub_connectors_api"
NS = "stub-connectors-ns"

CONNECTORS = "settings/connectors"


@pytest.fixture
def fernet_keys(settings):
    # CRYPTOGRAPHY_KEYS defaults to [] and encrypt() raises until a key is set.
    import base64

    key = base64.urlsafe_b64encode(b"a" * 32).decode()
    settings.CRYPTOGRAPHY_KEYS = [key]
    return key


class StubProvider(UsageProvider):
    key = STUB_KEY
    display_name = "Stub Provider"
    namespace = NS
    capabilities = frozenset({Capability.PER_MODEL})

    def __init__(self, *, tenant_id: int | None = None, creds: dict, config: dict):
        self.tenant_id = tenant_id
        self.creds = creds
        self.config = config

    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
        return cls(tenant_id=tenant_id, creds=creds, config=config)

    def probe(self) -> ProbeResult:
        admin_key = self.creds.get("admin_key")
        if admin_key == "bad":
            return ProbeResult(ok=False, hint="That looks like an API key, not an admin key.")
        if admin_key == "raise":
            # The failure this test guards: a vendor client's exception text
            # can carry the credential it just failed to authenticate with.
            raise RuntimeError("sk-secret-in-message")
        return ProbeResult(ok=True)

    def fetch(self, window):
        return []


@pytest.fixture
def stub_provider():
    """Register the stub under a throwaway key, the way
    `test_connector_sync_generic.py` registers its own."""
    base.register(StubProvider)
    yield StubProvider


def _url(tenant, *parts: str) -> str:
    return f"/api/v1/orgs/{tenant.slug}/{'/'.join(parts)}"


def _login_as(client, make_user, make_member, tenant, role, email="caller@example.com"):
    user = make_user(email)
    make_member(user, tenant, role)
    client.force_login(user)
    return user


def test_available_lists_registry_and_connections_are_empty_for_a_new_tenant(
    client, make_tenant, make_user, make_member, stub_provider
):
    tenant = make_tenant("acme-connectors-1")
    _login_as(client, make_user, make_member, tenant, Role.OWNER)

    response = client.get(_url(tenant, CONNECTORS))

    assert response.status_code == 200
    body = response.json()
    stub = next(d for d in body["available"] if d["key"] == STUB_KEY)
    assert stub["kind"] == "usage"
    assert body["connections"] == []


def test_admin_creates_a_connection_and_the_secret_never_appears_in_any_response(
    client, make_tenant, make_user, make_member, stub_provider, fernet_keys
):
    tenant = make_tenant("acme-connectors-2")
    _login_as(client, make_user, make_member, tenant, Role.ADMIN)
    secret = "sk-do-not-leak-this-value"

    created = client.post(
        _url(tenant, CONNECTORS),
        {"provider": STUB_KEY, "creds": {"admin_key": secret}, "config": {}},
        content_type="application/json",
    )
    assert created.status_code == 201
    assert secret.encode() not in created.content

    listed = client.get(_url(tenant, CONNECTORS))
    assert secret.encode() not in listed.content

    connection = ConnectorConnection.objects.get(tenant=tenant, provider=STUB_KEY)
    assert connection.creds == {"admin_key": secret}


def test_a_rejected_probe_stores_nothing(
    client, make_tenant, make_user, make_member, stub_provider, fernet_keys
):
    tenant = make_tenant("acme-connectors-3")
    _login_as(client, make_user, make_member, tenant, Role.OWNER)

    response = client.post(
        _url(tenant, CONNECTORS),
        {"provider": STUB_KEY, "creds": {"admin_key": "bad"}, "config": {}},
        content_type="application/json",
    )

    assert response.status_code == 400
    assert ConnectorConnection.objects.count() == 0


def test_probe_endpoint_does_not_store(
    client, make_tenant, make_user, make_member, stub_provider, fernet_keys
):
    tenant = make_tenant("acme-connectors-4")
    _login_as(client, make_user, make_member, tenant, Role.OWNER)

    response = client.post(
        _url(tenant, f"connectors/{STUB_KEY}/probe"),
        {"creds": {"admin_key": "whatever"}, "config": {}},
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert ConnectorConnection.objects.count() == 0


def test_a_plain_member_cannot_create_or_delete(
    client, make_tenant, make_user, make_member, stub_provider, fernet_keys
):
    tenant = make_tenant("acme-connectors-5")
    _login_as(client, make_user, make_member, tenant, Role.MEMBER)

    created = client.post(
        _url(tenant, CONNECTORS),
        {"provider": STUB_KEY, "creds": {"admin_key": "x"}, "config": {}},
        content_type="application/json",
    )
    assert created.status_code == 403

    deleted = client.delete(_url(tenant, f"{CONNECTORS}/{STUB_KEY}"))
    assert deleted.status_code == 403


def test_delete_removes_the_connection(
    client, make_tenant, make_user, make_member, stub_provider, fernet_keys
):
    tenant = make_tenant("acme-connectors-6")
    _login_as(client, make_user, make_member, tenant, Role.OWNER)
    client.post(
        _url(tenant, CONNECTORS),
        {"provider": STUB_KEY, "creds": {"admin_key": "x"}, "config": {}},
        content_type="application/json",
    )
    assert ConnectorConnection.objects.count() == 1

    deleted = client.delete(_url(tenant, f"{CONNECTORS}/{STUB_KEY}"))
    assert deleted.status_code == 204

    listed = client.get(_url(tenant, CONNECTORS))
    assert listed.json()["connections"] == []

    # A foreign tenant's connection is invisible, not merely forbidden --
    # invariant 3 (404, never 403) applies to this surface like any other.
    other_tenant = make_tenant("acme-connectors-6-other")
    _login_as(
        client, make_user, make_member, other_tenant, Role.OWNER, email="outsider@example.com"
    )
    response = client.delete(_url(tenant, f"{CONNECTORS}/{STUB_KEY}"))
    assert response.status_code == 404


def test_reconciliation_returns_per_provider_rows(
    client, make_tenant, make_user, make_member, stub_provider
):
    tenant = make_tenant("acme-connectors-7")
    _login_as(client, make_user, make_member, tenant, Role.OWNER)
    today = date.today()

    ProviderDay.objects.create(
        tenant=tenant,
        provider=NS,
        day=today,
        subject_id="dev-a@example.com",
        model="stub-model",
        cost_usd_vendor_micros=1_000_000,
        cost_usd_derived_micros=1_200_000,
    )
    ProviderDay.objects.create(
        tenant=tenant,
        provider=NS,
        day=today,
        subject_id="dev-b@example.com",
        model="stub-model",
        cost_usd_vendor_micros=500_000,
        cost_usd_derived_micros=400_000,
    )

    response = client.get(_url(tenant, f"{CONNECTORS}/reconciliation"))

    assert response.status_code == 200
    body = response.json()
    row = next(p for p in body["providers"] if p["provider"] == NS)
    assert row["rows"] == 2
    assert row["vendor_micros"] == 1_500_000
    assert row["derived_micros"] == 1_600_000
    assert row["delta_micros"] == 100_000


def test_vendor_exception_text_is_not_echoed(
    client, make_tenant, make_user, make_member, stub_provider, fernet_keys
):
    tenant = make_tenant("acme-connectors-8")
    _login_as(client, make_user, make_member, tenant, Role.OWNER)

    response = client.post(
        _url(tenant, f"connectors/{STUB_KEY}/probe"),
        {"creds": {"admin_key": "raise"}, "config": {}},
        content_type="application/json",
    )

    assert response.status_code == 502
    assert b"sk-secret-in-message" not in response.content
