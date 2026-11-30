"""GET /api/v1/orgs/{slug}/spend-flow -- the view layer only.

`analytics.queries.spend_flow` is proven against a real ClickHouse in
`test_spend_flow_clickhouse.py`; this file monkeypatches it, the same way
`test_agents_view.py` stubs `analytics.agents.agent_summary`, so no ClickHouse
is needed here. What is under test is that the view builds `Window`/`Scope`
from the request the same way every other analytics view does, and that the
response is exactly what the query layer returned -- there is no
view-specific reshaping to get wrong.
"""

from __future__ import annotations

from datetime import date

import pytest

from accounts.models import Role
from analytics import queries as queries_module

pytestmark = pytest.mark.django_db


def _flow(**overrides) -> dict:
    body = {
        "unit": "usd_micros",
        "estimated": True,
        "window": {"start": "2026-08-01", "end": "2026-08-31"},
        "person": {
            "model_repo": {"nodes": [], "links": [], "suppressed": False},
            "developer_repo": {"nodes": [], "links": [], "suppressed": False},
        },
        "agent": {
            "service_model": {"nodes": [], "links": []},
            "service_repo": {"nodes": [], "links": []},
        },
    }
    body.update(overrides)
    return body


def test_a_member_can_read_spend_flow(client, monkeypatch, make_tenant, make_user, make_member):
    tenant = make_tenant("acme-spend-flow")
    user = make_user("dev@acme-spend-flow.example")
    make_member(user, tenant, Role.MEMBER)

    captured = {}

    def _fake(window, scope):
        captured["tenant_id"] = window.tenant_id
        captured["start"] = window.start
        captured["end"] = window.end
        captured["role"] = scope.role
        return _flow()

    monkeypatch.setattr(queries_module, "spend_flow", _fake)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/spend-flow")

    assert response.status_code == 200
    assert response.json() == _flow()
    assert captured["tenant_id"] == str(tenant.pk)
    assert captured["role"] == Role.MEMBER


def test_window_query_params_reach_the_query_layer(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant("acme-spend-flow-window")
    user = make_user("dev@acme-spend-flow-window.example")
    make_member(user, tenant, Role.OWNER)

    captured = {}

    def _fake(window, scope):
        captured["start"] = window.start
        captured["end"] = window.end
        return _flow()

    monkeypatch.setattr(queries_module, "spend_flow", _fake)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/spend-flow?start=2026-01-01&end=2026-01-15")

    assert response.status_code == 200
    assert captured["start"] == date(2026, 1, 1)
    assert captured["end"] == date(2026, 1, 15)


def test_default_window_is_the_trailing_thirty_days(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """No window params -- the same 30-day default `WindowParams` gives every
    other analytics view."""
    tenant = make_tenant("acme-spend-flow-default")
    user = make_user("dev@acme-spend-flow-default.example")
    make_member(user, tenant, Role.MEMBER)

    captured = {}

    def _fake(window, scope):
        captured["span_days"] = (window.end - window.start).days
        return _flow()

    monkeypatch.setattr(queries_module, "spend_flow", _fake)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/spend-flow")

    assert response.status_code == 200
    assert captured["span_days"] == 30


def test_a_non_member_cannot_read_spend_flow(client, make_tenant, make_user):
    tenant = make_tenant("acme-spend-flow-outsider")
    user = make_user("outsider@acme-spend-flow-outsider.example")

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/spend-flow")

    # A foreign caller gets 404, never 403 -- a 403 confirms the organisation
    # exists (CLAUDE.md invariant 3), and `test_tenant_isolation.py` sweeps
    # this route automatically for the same reason.
    assert response.status_code == 404


def test_response_body_is_returned_verbatim(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """The view does no reshaping -- whatever `spend_flow` returns is the body."""
    tenant = make_tenant("acme-spend-flow-verbatim")
    user = make_user("dev@acme-spend-flow-verbatim.example")
    make_member(user, tenant, Role.OWNER)

    body = _flow(
        agent={
            "service_model": {
                "nodes": [
                    {
                        "id": "service:svc-a",
                        "kind": "service",
                        "label": "svc-a",
                        "cost_usd_micros": 100,
                    }
                ],
                "links": [],
            },
            "service_repo": {"nodes": [], "links": []},
        }
    )
    monkeypatch.setattr(queries_module, "spend_flow", lambda window, scope: body)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/spend-flow")

    assert response.status_code == 200
    assert response.json() == body
