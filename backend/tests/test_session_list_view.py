"""The session-list endpoint: GET /api/v1/orgs/{slug}/sessions.

`analytics.sessions.session_list` itself is proven against a real ClickHouse in
`test_session_panels_clickhouse.py`; this file is the view layer only, so it
monkeypatches that function with canned rows keyed by developer -- the same
pattern `test_session_panel_view.py` uses for `session_panel`, and for the same
reason: no ClickHouse required to test access control.

A session row names exactly one developer, so this endpoint follows the same
rule as `SessionDetailView` rather than the group-size floor the aggregate list
views use: everyone sees their own sessions, and only a caller whose role and
data policy allow naming individuals generally sees anyone else's. Never a
403 -- CLAUDE.md invariant 3.
"""

from __future__ import annotations

import pytest

from accounts.models import Role
from analytics import sessions as sessions_module
from analytics.queries import Metric
from tenants.models import DataPolicy, Developer

pytestmark = pytest.mark.django_db


def _row(session_id: str, developer_id: str) -> dict:
    return {
        "session_id": session_id,
        "tool": "claude_code",
        "developer_id": developer_id,
        "started_at": "2026-08-20T10:00:00",
        "ended_at": "2026-08-20T10:05:00",
        "models": ["claude-sonnet-4-5"],
        "requests": Metric(3, "count").as_dict(),
        "tokens_total": Metric(500, "tokens").as_dict(),
        "cost_usd_derived_micros": Metric(1200, "usd_micros", estimated=True).as_dict(),
    }


def _stub_session_list(
    monkeypatch, *, tenant_id: str, rows_by_developer: dict[str, list[dict]]
) -> None:
    """A canned stand-in that filters like the real SQL would.

    Real `session_list` filters by `developer_id` in ClickHouse; a fake that
    ignored the argument and always returned everything would let a view bug
    (forgetting to pass the filter down) pass unnoticed.
    """

    def _fake(tid, *, developer_id=None, repo_key=None, pr_number=None, since, until, limit=50):
        assert tid == tenant_id
        if developer_id is None:
            return [row for rows in rows_by_developer.values() for row in rows]
        return list(rows_by_developer.get(developer_id, []))

    monkeypatch.setattr(sessions_module, "session_list", _fake)


def test_owner_under_individual_policy_sees_every_developers_sessions(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant("acme-sess-ind", reporting_granularity=DataPolicy.Granularity.INDIVIDUAL)
    owner = make_user("owner@acme-sess-ind.example")
    make_member(owner, tenant, Role.OWNER)

    _stub_session_list(
        monkeypatch,
        tenant_id=str(tenant.pk),
        rows_by_developer={
            "dev-a": [_row("sess-a", "dev-a")],
            "dev-b": [_row("sess-b", "dev-b")],
        },
    )

    client.force_login(owner)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions")

    assert response.status_code == 200
    body = response.json()
    assert body["suppressed"] is False
    assert "reason" not in body
    assert {row["session_id"] for row in body["sessions"]} == {"sess-a", "sess-b"}


def test_plain_member_under_team_only_sees_only_own_sessions(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """No `developer_id` filter given: defaults to the caller's own rows, and
    the canned rows for another developer must not survive the request."""
    tenant = make_tenant("acme-sess-team")  # default policy is TEAM_ONLY
    developer = Developer.objects.create(tenant=tenant, display_name="Me")
    member = make_user("member@acme-sess-team.example")
    member.developer = developer
    member.save()
    make_member(member, tenant, Role.MEMBER)

    _stub_session_list(
        monkeypatch,
        tenant_id=str(tenant.pk),
        rows_by_developer={
            str(developer.pk): [_row("sess-mine", str(developer.pk))],
            "dev-other": [_row("sess-other", "dev-other")],
        },
    )

    client.force_login(member)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions")

    assert response.status_code == 200
    body = response.json()
    assert body["suppressed"] is False
    assert {row["session_id"] for row in body["sessions"]} == {"sess-mine"}


def test_explicit_foreign_developer_id_is_suppressed_under_team_only(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant("acme-sess-foreign")  # default policy is TEAM_ONLY
    developer = Developer.objects.create(tenant=tenant, display_name="Me")
    member = make_user("member@acme-sess-foreign.example")
    member.developer = developer
    member.save()
    make_member(member, tenant, Role.MEMBER)

    _stub_session_list(
        monkeypatch,
        tenant_id=str(tenant.pk),
        rows_by_developer={"dev-other": [_row("sess-other", "dev-other")]},
    )

    client.force_login(member)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions?developer_id=dev-other")

    assert response.status_code == 200
    assert response.json() == {
        "sessions": [],
        "suppressed": True,
        "reason": "individual_reporting_disabled",
    }


def test_member_with_no_linked_developer_is_suppressed_under_team_only(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """No self row to default to, so there is nothing this caller may see."""
    tenant = make_tenant("acme-sess-unlinked")  # default policy is TEAM_ONLY
    member = make_user("unlinked@acme-sess-unlinked.example")
    make_member(member, tenant, Role.MEMBER)

    _stub_session_list(
        monkeypatch,
        tenant_id=str(tenant.pk),
        rows_by_developer={"dev-other": [_row("sess-other", "dev-other")]},
    )

    client.force_login(member)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions")

    assert response.status_code == 200
    assert response.json() == {
        "sessions": [],
        "suppressed": True,
        "reason": "individual_reporting_disabled",
    }


def test_foreign_tenant_slug_is_404(client, user_b, tenant_a):
    """The explicit case; test_tenant_isolation.py's sweep covers this route too."""
    client.force_login(user_b)
    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/sessions")

    assert response.status_code == 404


def test_pr_number_reaches_session_list(client, monkeypatch, make_tenant, make_user, make_member):
    """The view is a thin pass-through here: `?pr_number=` becomes the
    `pr_number` keyword argument `session_list` resolves against
    `session_pr_link`, proven for real in `test_session_panels_clickhouse.py`."""
    tenant = make_tenant("acme-sess-pr", reporting_granularity=DataPolicy.Granularity.INDIVIDUAL)
    owner = make_user("owner@acme-sess-pr.example")
    make_member(owner, tenant, Role.OWNER)

    captured: dict = {}

    def _fake(tid, *, developer_id=None, repo_key=None, pr_number=None, since, until, limit=50):
        captured["pr_number"] = pr_number
        return []

    monkeypatch.setattr(sessions_module, "session_list", _fake)

    client.force_login(owner)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions?pr_number=42")

    assert response.status_code == 200
    assert captured["pr_number"] == 42


def test_a_non_numeric_pr_number_is_refused(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant(
        "acme-sess-pr-bad", reporting_granularity=DataPolicy.Granularity.INDIVIDUAL
    )
    owner = make_user("owner@acme-sess-pr-bad.example")
    make_member(owner, tenant, Role.OWNER)

    client.force_login(owner)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/sessions?pr_number=not-a-number")

    assert response.status_code == 400
