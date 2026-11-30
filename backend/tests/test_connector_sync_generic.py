"""Tests for the generic (non-Anthropic) vendor sync.

The provider under test is a stub monkeypatched into `connectors.base`'s
registry, so nothing here talks to a vendor. The stub returns known
`UsageRecord`s and the assertions check the pipeline that wraps it: pricing,
persistence, idempotency, error capture and reconciliation.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from connectors import base, generic
from connectors.base import (
    AgentRef,
    BillingMode,
    Capability,
    ManagedAgentProvider,
    ProbeResult,
    SubjectKind,
    SubjectRef,
    TokenCounts,
    UsageProvider,
    UsageRecord,
    Window,
)
from connectors.generic import ConnectorConnection, ProviderDay, sync_connection
from connectors.reconcile import reconciliation_by_provider

STUB_KEY = "test_stub"
NS = "acme-vendor"


@pytest.fixture
def fernet_keys(settings):
    # CRYPTOGRAPHY_KEYS defaults to [] and encrypt() raises until a key is set.
    import base64

    key = base64.urlsafe_b64encode(b"a" * 32).decode()
    settings.CRYPTOGRAPHY_KEYS = [key]
    return key


class StubUsageProvider(UsageProvider):
    key = STUB_KEY
    display_name = "Stub"
    namespace = NS
    capabilities = frozenset({Capability.PER_MODEL})

    records: list[UsageRecord] = []
    raised: BaseException | None = None

    def __init__(self, *, tenant_id: int | None = None, creds: dict, config: dict):
        self.tenant_id = tenant_id

    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
        return cls(tenant_id=tenant_id, creds=creds, config=config)

    def probe(self) -> ProbeResult:
        return ProbeResult(ok=True)

    def fetch(self, window: Window):
        if self.raised is not None:
            raise self.raised
        return list(self.records)


class StubManagedProvider(ManagedAgentProvider):
    key = "test_managed_stub"
    display_name = "Managed Stub"
    namespace = "managed-stub"
    capabilities = frozenset({Capability.PER_SUBJECT_USAGE})

    agents: list[AgentRef] = []
    records: list[UsageRecord] = []

    def __init__(self, *, tenant_id: int | None = None, creds: dict, config: dict):
        self.tenant_id = tenant_id

    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
        return cls(tenant_id=tenant_id, creds=creds, config=config)

    def probe(self) -> ProbeResult:
        return ProbeResult(ok=True)

    def discover(self):
        return list(self.agents)

    def fetch(self, window: Window, agents=None):
        return list(self.records)


@pytest.fixture
def patched_provider(monkeypatch):
    """Register the stub under a throwaway key and restore afterward."""
    base.register(StubUsageProvider)
    monkeypatch.setattr(StubUsageProvider, "records", [])
    monkeypatch.setattr(StubUsageProvider, "raised", None)
    yield StubUsageProvider


@pytest.fixture
def patched_managed(monkeypatch):
    base.register(StubManagedProvider)
    monkeypatch.setattr(StubManagedProvider, "agents", [])
    monkeypatch.setattr(StubManagedProvider, "records", [])
    yield StubManagedProvider


def _record(
    *,
    day: date,
    model: str = "stub-model",
    subject_id: str = "dev@example.com",
    input_tokens: int = 100,
    output_tokens: int = 50,
    billing_mode: BillingMode = BillingMode.METERED,
    vendor_micros: int | None = 1234,
    namespace: str = NS,
) -> UsageRecord:
    return UsageRecord(
        day=day,
        subject=SubjectRef(kind=SubjectKind.PERSON, external_id=subject_id, namespace=namespace),
        model=model,
        tokens=TokenCounts(input=input_tokens, output=output_tokens),
        billing_mode=billing_mode,
        cost_vendor_micros=vendor_micros,
    )


def _connection(tenant, *, provider: str = STUB_KEY, enabled: bool = True) -> ConnectorConnection:
    conn = ConnectorConnection.objects.create(tenant=tenant, provider=provider, enabled=enabled)
    conn.set_creds({"api_key": "secret"})
    conn.save()
    return conn


@pytest.mark.django_db
def test_sync_prices_and_persists(patched_provider, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    day = date.today()
    StubUsageProvider.records = [
        _record(day=day, input_tokens=200, output_tokens=0, vendor_micros=42)
    ]
    conn = _connection(tenant)

    result = sync_connection(conn)

    assert result["rows"] == 1
    row = ProviderDay.objects.get(tenant=tenant, provider=NS, day=day)
    assert row.subject_id == "dev@example.com"
    assert row.input_tokens == 200
    assert row.cost_usd_vendor_micros == 42
    # Derived is our number, not the vendor's; it is only asserted as set and
    # distinct from the vendor figure, since the stub model has no price row.
    assert row.cost_usd_derived_micros is not None
    assert row.cost_usd_derived_micros != 42


@pytest.mark.django_db
def test_sync_marks_partial_when_price_missing(patched_provider, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    day = date.today()
    # A namespace with no price book: cost_micros returns 0 with a missing type.
    StubUsageProvider.records = [
        _record(day=day, namespace="no-such-vendor", input_tokens=100, vendor_micros=None)
    ]
    conn = _connection(tenant)

    sync_connection(conn)

    row = ProviderDay.objects.get(tenant=tenant, provider="no-such-vendor", day=day)
    assert row.derived_is_partial is True
    assert row.cost_usd_derived_micros == 0


@pytest.mark.django_db
def test_sync_is_idempotent_on_rerun(patched_provider, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    day = date.today()
    StubUsageProvider.records = [_record(day=day)]
    conn = _connection(tenant)

    sync_connection(conn)
    sync_connection(conn)

    assert ProviderDay.objects.filter(tenant=tenant).count() == 1


@pytest.mark.django_db
def test_sync_records_error_without_raising(patched_provider, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    conn = _connection(tenant)
    conn.record_error("")  # start clean
    StubUsageProvider.raised = base.ProviderError("boom")

    # sync_connection raises the error (it does not swallow); the task wrapper
    # is what records it. Exercise the task via the decorated function's inner
    # behaviour by calling the task directly.
    from connectors.generic import sync_connector

    result = sync_connector.run(conn.id)

    assert result["status"] == "error"
    assert "boom" in result["error"]
    conn.refresh_from_db()
    assert "boom" in conn.last_error
    assert conn.last_error_at is not None


@pytest.mark.django_db
def test_sync_disabled_connection_returns_disabled(patched_provider, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    conn = _connection(tenant, enabled=False)

    from connectors.generic import sync_connector

    result = sync_connector.run(conn.id)
    assert result["status"] == "disabled"


@pytest.mark.django_db
def test_reconciliation_by_provider_sums(patched_provider, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    today = date.today()
    # Write rows directly so the reconciliation input is precise and independent
    # of pricing.
    for i in range(3):
        ProviderDay.objects.create(
            tenant=tenant,
            provider=NS,
            day=today - timedelta(days=i),
            subject_id=f"dev{i}@example.com",
            model="stub-model",
            cost_usd_vendor_micros=1000 * (i + 1),
            cost_usd_derived_micros=1500 * (i + 1),
            derived_is_partial=False,
        )

    out = reconciliation_by_provider(tenant.id, today - timedelta(days=10), today)

    assert NS in out
    entry = out[NS]
    assert entry["vendor_micros"] == 1000 + 2000 + 3000
    assert entry["derived_micros"] == 1500 + 3000 + 4500
    assert entry["delta_micros"] == (1500 + 3000 + 4500) - (1000 + 2000 + 3000)
    assert entry["rows"] == 3
    assert entry["provisional"] is True  # today is inside FINALITY_DAYS


@pytest.mark.django_db
def test_managed_discover_records_coverage(patched_managed, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    StubManagedProvider.agents = [
        AgentRef(external_id="agent-1", display_name="one"),
        AgentRef(external_id="agent-2", display_name="two"),
    ]
    # Only agent-1 emits usage; agent-2 must still surface as a coverage fact.
    StubManagedProvider.records = [
        UsageRecord(
            day=date.today(),
            subject=AgentRef(external_id="agent-1").as_subject("managed-stub"),
            model="m",
            tokens=TokenCounts(input=10),
            billing_mode=BillingMode.METERED,
            cost_vendor_micros=None,
        )
    ]
    conn = _connection(tenant, provider="test_managed_stub")

    result = sync_connection(conn)

    assert result["coverage"] == 1
    rows = ProviderDay.objects.filter(tenant=tenant).order_by("subject_id")
    assert rows.count() == 2
    coverage_row = rows.get(subject_id="agent-2")
    assert coverage_row.model == ""
    assert coverage_row.input_tokens == 0
    assert coverage_row.cost_usd_derived_micros == 0
    assert coverage_row.derived_is_partial is False
    assert coverage_row.billing_mode == "unknown"


@pytest.mark.django_db
def test_build_usage_row_maps_billing_mode(patched_provider, make_tenant, fernet_keys):
    tenant = make_tenant("acme")
    day = date.today()

    for mode, expected in [
        (BillingMode.METERED, "metered"),
        (BillingMode.SUBSCRIPTION, "subscription"),
        (BillingMode.COMMITTED, "committed"),
        (BillingMode.UNKNOWN, "unknown"),
    ]:
        ProviderDay.objects.filter(tenant=tenant).delete()
        generic.build_usage_row(
            tenant.id,
            _record(day=day, subject_id=f"x-{mode}", billing_mode=mode, vendor_micros=None),
        )
        row = ProviderDay.objects.get(tenant=tenant, subject_id=f"x-{mode}")
        assert row.billing_mode == expected
