"""GET /api/v1/orgs/{slug}/agents -- the view layer only.

`analytics.agents.agent_summary` is proven against a real ClickHouse in
`test_agent_spend_clickhouse.py`; this file monkeypatches it, the same way
`test_session_panel_view.py` stubs `analytics.sessions.session_panel`, so no
ClickHouse is needed here. What is under test is that the view wires the
`environment`/`team` query params through and that access control is the
ordinary tenant-membership gate -- there is deliberately no suppression
branch to test, because agent spend has none (docs/subject-model.md).
"""

from __future__ import annotations

import pytest

from accounts.models import Role
from analytics import agents as agents_module

pytestmark = pytest.mark.django_db


def _row(**overrides) -> dict:
    row = {
        "agent_service": "invoice-extractor",
        "agent_environment": "prod",
        "owning_team": "platform",
        "model": "claude-sonnet-4-5",
        "requests": 10,
        "cost": {
            "value": 5000,
            "unit": "usd_micros",
            "attribution": {},
            "estimated": True,
            "suppressed": False,
        },
        "vendor_cost": {
            "value": 4800,
            "unit": "usd_micros",
            "attribution": {},
            "estimated": False,
            "suppressed": False,
        },
        "input_tokens": {
            "value": 1000,
            "unit": "tokens",
            "attribution": {},
            "estimated": False,
            "suppressed": False,
        },
        "output_tokens": {
            "value": 200,
            "unit": "tokens",
            "attribution": {},
            "estimated": False,
            "suppressed": False,
        },
        "customers": 3,
    }
    row.update(overrides)
    return row


def test_a_member_can_read_agent_spend_with_no_suppression(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """Unlike /developers, a plain member sees agent rows outright -- there is
    no individual-reporting floor on this side of the subject model."""
    tenant = make_tenant("acme-agents")
    user = make_user("dev@acme-agents.example")
    make_member(user, tenant, Role.MEMBER)

    captured = {}

    def _fake(window, *, environment=None, team=None):
        captured["tenant_id"] = window.tenant_id
        captured["environment"] = environment
        captured["team"] = team
        return [_row()]

    monkeypatch.setattr(agents_module, "agent_summary", _fake)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/agents?environment=prod&team=platform")

    assert response.status_code == 200
    body = response.json()
    assert body["results"] == [_row()]
    assert captured["tenant_id"] == str(tenant.pk)
    assert captured["environment"] == "prod"
    assert captured["team"] == "platform"


def test_missing_filters_are_passed_through_as_none(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant("acme-agents-nofilter")
    user = make_user("dev@acme-agents-nofilter.example")
    make_member(user, tenant, Role.MEMBER)

    captured = {}

    def _fake(window, *, environment=None, team=None):
        captured["environment"] = environment
        captured["team"] = team
        return []

    monkeypatch.setattr(agents_module, "agent_summary", _fake)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/agents")

    assert response.status_code == 200
    assert captured["environment"] is None
    assert captured["team"] is None
