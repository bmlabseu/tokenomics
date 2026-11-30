"""The per-session stats-strip endpoint: GET /api/v1/orgs/{slug}/sessions/{id}.

`analytics.sessions.session_panel` itself is proven against a real ClickHouse
in `test_session_panels_clickhouse.py`; this file is the view layer only, so
it monkeypatches that function with a canned dict the way `test_data_policy.py`
and `test_tenant_isolation.py` stub `analytics.queries` functions -- no
ClickHouse required.

What is under test here is access control: a session belongs to exactly one
developer, so (per CLAUDE.md invariant 3 and the GDPR self-access carve-out in
`analytics.queries.Scope`) a caller may see it in full only if it is their own
session, or if their role and the tenant's data policy allow naming
individuals generally. Everyone else gets the same panel shape back with
every figure suppressed -- never a 403, and an unknown session or a foreign
tenant is always a 404.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from accounts.models import Role
from analytics import sessions as sessions_module
from analytics.queries import Metric
from ingest.models import Session as IngestSession
from ingest.models import SessionInterval
from tenants.models import DataPolicy, Developer

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)

CANNED_PANEL = {
    "tool": "claude_code",
    "models": ["claude-sonnet-4-5"],
    "started_at": "2026-08-20T10:00:00",
    "ended_at": "2026-08-20T10:05:00",
    "turns": Metric(3, "count").as_dict(),
    "steps": Metric(5, "count").as_dict(),
    "requests": Metric(5, "count").as_dict(),
    "llm_ms": Metric(12000, "ms").as_dict(),
    "ttft_ms": Metric(800, "ms", estimated=True).as_dict(),
    "tool_ms": Metric(400, "ms").as_dict(),
    "tokens": {
        "uncached_input": Metric(1000, "tokens").as_dict(),
        "cache_read": Metric(200, "tokens").as_dict(),
        "cache_write": Metric(50, "tokens").as_dict(),
        "output": Metric(300, "tokens").as_dict(),
        "reasoning": Metric(0, "tokens").as_dict(),
    },
    "context": {
        "window": Metric(200000, "tokens").as_dict(),
        "pressure_tokens": Metric(1200, "tokens").as_dict(),
    },
    "timeline": [
        {
            "turn": 1,
            "step": 1,
            "model": "claude-sonnet-4-5",
            "provider": "anthropic",
            "llm_ms": 2000,
            "tool_calls": [{"name": "bash", "tool_ms": 400, "success": True}],
            "tokens": {
                "uncached_input": 500,
                "cache_read": 100,
                "cache_write": 0,
                "output": 100,
                "reasoning": 0,
            },
            "ts": "2026-08-20T10:00:01",
        }
    ],
}


def _stub_panel(monkeypatch, *, session_id: str, tenant_id: str) -> None:
    def _fake(tid: str, sid: str):
        if tid == tenant_id and sid == session_id:
            return CANNED_PANEL
        return None

    monkeypatch.setattr(sessions_module, "session_panel", _fake)


def test_own_session_is_visible_to_a_plain_member(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """The GDPR self-access carve-out: your own session, under TEAM_ONLY."""
    tenant = make_tenant("acme-own")  # default policy is TEAM_ONLY
    developer = Developer.objects.create(tenant=tenant, display_name="Me")
    user = make_user("me@acme-own.example")
    user.developer = developer
    user.save()
    make_member(user, tenant, Role.MEMBER)

    IngestSession.objects.create(
        tenant=tenant,
        session_id="sess-own",
        developer=developer,
        started_at=T0,
        last_seen_at=T0,
    )
    session = IngestSession.objects.get(tenant=tenant, session_id="sess-own")
    SessionInterval.objects.create(
        tenant=tenant,
        session=session,
        seq=0,
        repo_key="github.com/acme/widgets",
        branch="main",
        valid_from=T0,
    )

    _stub_panel(monkeypatch, session_id="sess-own", tenant_id=str(tenant.pk))

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions/sess-own")

    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == "sess-own"
    assert body["repo_key"] == "github.com/acme/widgets"
    assert body["branch"] == "main"
    assert body["suppressed"] is False
    assert "reason" not in body
    assert body["turns"]["value"] == 3
    assert body["tokens"]["uncached_input"]["value"] == 1000
    assert body["context"]["pressure_tokens"]["value"] == 1200
    assert len(body["timeline"]) == 1


def test_another_developers_session_is_suppressed_under_team_only_policy(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant("acme-other")  # default policy is TEAM_ONLY
    other_developer = Developer.objects.create(tenant=tenant, display_name="Someone Else")
    IngestSession.objects.create(
        tenant=tenant,
        session_id="sess-other",
        developer=other_developer,
        started_at=T0,
        last_seen_at=T0,
    )

    viewer = make_user("viewer@acme-other.example")
    make_member(viewer, tenant, Role.MEMBER)

    _stub_panel(monkeypatch, session_id="sess-other", tenant_id=str(tenant.pk))

    client.force_login(viewer)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions/sess-other")

    assert response.status_code == 200
    body = response.json()
    assert body["suppressed"] is True
    assert body["reason"] == "individual_reporting_disabled"
    # The shape is unchanged, but every figure is zeroed -- Metric.as_dict()
    # forces value to None whenever suppressed is True.
    assert body["turns"] == Metric(0, "count", suppressed=True).as_dict()
    assert body["tokens"]["uncached_input"]["value"] is None
    assert body["tokens"]["uncached_input"]["suppressed"] is True
    assert body["context"]["pressure_tokens"]["value"] is None
    # Categorical facts about the run are not per-figure, so they survive.
    assert body["tool"] == "claude_code"
    assert body["models"] == ["claude-sonnet-4-5"]
    # The timeline carries bare ints, not Metric envelopes -- it is dropped
    # entirely rather than partially redacted.
    assert body["timeline"] == []


def test_owner_under_individual_policy_sees_any_developers_session(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant("acme-ind", reporting_granularity=DataPolicy.Granularity.INDIVIDUAL)
    other_developer = Developer.objects.create(tenant=tenant, display_name="Someone Else")
    IngestSession.objects.create(
        tenant=tenant,
        session_id="sess-ind",
        developer=other_developer,
        started_at=T0,
        last_seen_at=T0,
    )

    owner = make_user("owner@acme-ind.example")
    make_member(owner, tenant, Role.OWNER)

    _stub_panel(monkeypatch, session_id="sess-ind", tenant_id=str(tenant.pk))

    client.force_login(owner)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions/sess-ind")

    assert response.status_code == 200
    body = response.json()
    assert body["suppressed"] is False
    assert body["turns"]["value"] == 3
    assert len(body["timeline"]) == 1


def test_unknown_session_is_404(client, monkeypatch, make_tenant, make_user, make_member):
    tenant = make_tenant("acme-unknown")
    user = make_user("member@acme-unknown.example")
    make_member(user, tenant, Role.OWNER)

    _stub_panel(monkeypatch, session_id="sess-that-exists", tenant_id=str(tenant.pk))

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions/does-not-exist")

    assert response.status_code == 404


def test_foreign_tenant_slug_is_404(client, user_b, tenant_a):
    """The explicit case; test_tenant_isolation.py's sweep covers this route too."""
    client.force_login(user_b)
    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/sessions/whatever")

    assert response.status_code == 404
