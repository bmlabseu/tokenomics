"""The tenant-scoping chokepoint.

These tests are the reason `TenantQuery` exists: they make an unscoped query a
build failure rather than a production incident.
"""

from __future__ import annotations

import pytest

from analytics.guard import TenantQuery, UnscopedQuery


def test_rejects_sql_without_a_tenant_parameter():
    with pytest.raises(UnscopedQuery):
        TenantQuery("42").run("SELECT count() FROM fact_api_request")


def test_rejects_a_tenant_filter_that_is_interpolated_rather_than_bound():
    # The failure mode this catches: a developer "fixes" the first assertion by
    # formatting the tenant id into the string, which is both unsafe and
    # unverifiable.
    with pytest.raises(UnscopedQuery):
        TenantQuery("42").run("SELECT count() FROM fact_api_request WHERE tenant_id = '%s'")


def test_accepts_a_bound_tenant_parameter(monkeypatch):
    captured = {}

    class FakeResult:
        @staticmethod
        def named_results():
            return [{"n": 1}]

    class FakeClient:
        def query(self, sql, parameters):
            captured["sql"] = sql
            captured["parameters"] = parameters
            return FakeResult()

    monkeypatch.setattr("analytics.guard._clickhouse", lambda: FakeClient())

    rows = TenantQuery("42").run(
        "SELECT count() AS n FROM fact_api_request WHERE tenant_id = {tenant_id:String}",
        {"other": 1},
    )

    assert rows == [{"n": 1}]
    # Injected by the guard, not supplied by the caller -- a caller who cannot
    # pass a tenant id cannot pass the wrong one.
    assert captured["parameters"]["tenant_id"] == "42"
    assert captured["parameters"]["other"] == 1


def test_caller_supplied_tenant_id_cannot_win(monkeypatch):
    captured = {}

    class FakeResult:
        @staticmethod
        def named_results():
            return []

    class FakeClient:
        def query(self, sql, parameters):
            captured.update(parameters)
            return FakeResult()

    monkeypatch.setattr("analytics.guard._clickhouse", lambda: FakeClient())

    TenantQuery("42").run(
        "SELECT 1 FROM fact_api_request WHERE tenant_id = {tenant_id:String}",
        {"tenant_id": "999"},  # a different tenant, passed deliberately
    )

    assert captured["tenant_id"] == "42"


def _fake_clickhouse(monkeypatch, captured):
    class FakeResult:
        @staticmethod
        def named_results():
            return []

    class FakeClient:
        def query(self, sql, parameters):
            captured.update(parameters)
            return FakeResult()

    monkeypatch.setattr("analytics.guard._clickhouse", lambda: FakeClient())


SCOPED = "SELECT 1 FROM agg_developer_daily WHERE tenant_id = {tenant_id:String}"
SUPPRESSING = SCOPED + " AND NOT has({withheld:Array(String)}, developer_id)"


@pytest.mark.django_db
def test_a_suppressing_query_gets_its_objection_list_without_asking(monkeypatch, tenant_a):
    """The same rule as tenant_id, and the same reason.

    A caller who has to remember a suppression parameter is a caller who will
    one day forget it, and the failure is a developer named after they asked
    not to be.
    """
    from tenants.models import Developer

    objector = Developer.objects.create(
        tenant=tenant_a, display_name="Ada", excluded_from_reporting=True
    )
    Developer.objects.create(tenant=tenant_a, display_name="Grace")

    captured = {}
    _fake_clickhouse(monkeypatch, captured)

    TenantQuery(str(tenant_a.pk)).run(SUPPRESSING)

    assert captured["withheld"] == [str(objector.pk)]


@pytest.mark.django_db
def test_a_caller_cannot_supply_an_emptier_objection_list(monkeypatch, tenant_a):
    """Overwritten, not defaulted. An override is how a suppression control
    gets quietly disabled by a caller who found it inconvenient."""
    from tenants.models import Developer

    objector = Developer.objects.create(
        tenant=tenant_a, display_name="Ada", excluded_from_reporting=True
    )

    captured = {}
    _fake_clickhouse(monkeypatch, captured)

    TenantQuery(str(tenant_a.pk)).run(SUPPRESSING, {"withheld": []})

    assert captured["withheld"] == [str(objector.pk)]


def test_a_query_that_names_nobody_pays_nothing_for_the_lookup(monkeypatch):
    """No django_db mark: touching Postgres here would fail this outright.

    Most analytical queries suppress nothing, and making every one of them pay
    a control-plane round trip to discover that would be a real cost for no
    behaviour.
    """
    captured = {}
    _fake_clickhouse(monkeypatch, captured)

    TenantQuery("42").run(SCOPED)

    assert "withheld" not in captured
