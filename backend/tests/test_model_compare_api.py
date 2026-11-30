"""GET /api/v1/orgs/{slug}/model-compare -- the view layer only.

`analytics.queries.model_compare` is proven against a real ClickHouse in
`test_model_compare_clickhouse.py`; this file monkeypatches it, the same way
`test_agents_view.py` stubs `analytics.agents.agent_summary`, so no ClickHouse
is needed here. What is under test is that the view wires the window through,
that access control is the ordinary tenant-membership gate -- there is no
`Scope`-shaped suppression branch to test, because model grain has none
(CLAUDE.md: person-suppression does not apply here) -- and that the envelope
shape a client would actually receive round-trips through the response.
"""

from __future__ import annotations

from datetime import date

import pytest

from accounts.models import Role
from analytics import views as views_module

pytestmark = pytest.mark.django_db


def _metric(value, unit="count", *, estimated=False, suppressed=False) -> dict:
    return {
        "value": value,
        "unit": unit,
        "attribution": {},
        "estimated": estimated,
        "suppressed": suppressed,
    }


def _row(**overrides) -> dict:
    row = {
        "model": "claude-sonnet-4-5",
        "requests": _metric(25),
        "sessions": _metric(1),
        "cost": _metric(25_000, "usd_micros", estimated=True),
        "cost_per_session": _metric(25_000, "usd_micros", estimated=True),
        "input_tokens": _metric(2500, "tokens"),
        "output_tokens": _metric(1250, "tokens"),
        "cache_hit_rate": _metric(0.3333, "ratio"),
        "tool_calls_per_session": _metric(10),
        "tool_failure_rate": _metric(0.2, "ratio"),
        "edited_lines": _metric(15),
        "cost_per_edited_line": _metric(1667, "usd_micros", estimated=True),
        "avg_output_per_request": _metric(50, "tokens"),
    }
    row.update(overrides)
    return row


def test_a_member_can_read_model_compare(client, monkeypatch, make_tenant, make_user, make_member):
    tenant = make_tenant("acme-model-compare")
    user = make_user("dev@acme-model-compare.example")
    make_member(user, tenant, Role.MEMBER)

    captured = {}

    def _fake(window):
        captured["tenant_id"] = window.tenant_id
        captured["start"] = window.start
        captured["end"] = window.end
        return {"results": [_row()], "min_requests": 20, "folded_models": 1}

    monkeypatch.setattr(views_module.queries, "model_compare", _fake)

    client.force_login(user)
    response = client.get(
        f"/api/v1/orgs/{tenant.slug}/model-compare?start=2026-08-01&end=2026-08-31"
    )

    assert response.status_code == 200
    body = response.json()
    assert body == {"results": [_row()], "min_requests": 20, "folded_models": 1}
    assert captured["tenant_id"] == str(tenant.pk)
    assert captured["start"] == date(2026, 8, 1)
    assert captured["end"] == date(2026, 8, 31)


def test_a_non_member_gets_404_not_403(client, make_tenant, make_user, tenant_a, user_b):
    """CLAUDE.md invariant 3: a foreign tenant slug must not confirm the
    organisation exists. `test_tenant_isolation.py` sweeps this route
    automatically too; this pins the same claim locally."""
    client.force_login(user_b)

    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/model-compare")

    assert response.status_code == 404


def test_default_window_is_the_last_thirty_days(
    client, monkeypatch, make_tenant, make_user, make_member
):
    tenant = make_tenant("acme-model-compare-default-window")
    user = make_user("dev@acme-model-compare-default-window.example")
    make_member(user, tenant, Role.MEMBER)

    captured = {}

    def _fake(window):
        captured["span_days"] = (window.end - window.start).days
        return {"results": [], "min_requests": 20, "folded_models": 0}

    monkeypatch.setattr(views_module.queries, "model_compare", _fake)

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/model-compare")

    assert response.status_code == 200
    assert captured["span_days"] == 30


def test_the_envelope_shape_is_what_the_serializer_promises(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """Every numeric field is a `{value, unit, attribution, estimated,
    suppressed}` envelope (CLAUDE.md invariant 6) -- checked field by field
    rather than trusting `_row()`'s own shape, so a regression in the view or
    the serializer's field list shows up here."""
    tenant = make_tenant("acme-model-compare-envelope")
    user = make_user("dev@acme-model-compare-envelope.example")
    make_member(user, tenant, Role.MEMBER)

    monkeypatch.setattr(
        views_module.queries,
        "model_compare",
        lambda window: {"results": [_row()], "min_requests": 20, "folded_models": 0},
    )

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/model-compare")

    assert response.status_code == 200
    row = response.json()["results"][0]

    numeric_fields = [
        "requests",
        "sessions",
        "cost",
        "cost_per_session",
        "input_tokens",
        "output_tokens",
        "cache_hit_rate",
        "tool_calls_per_session",
        "tool_failure_rate",
        "edited_lines",
        "cost_per_edited_line",
        "avg_output_per_request",
    ]
    for field in numeric_fields:
        envelope = row[field]
        assert set(envelope) == {"value", "unit", "attribution", "estimated", "suppressed"}, field

    assert row["cost"]["estimated"] is True
    assert row["cache_hit_rate"]["unit"] == "ratio"
    assert row["tool_failure_rate"]["unit"] == "ratio"


def test_a_model_with_no_line_data_reports_null_not_zero(
    client, monkeypatch, make_tenant, make_user, make_member
):
    """`edited_lines`/`cost_per_edited_line` are `None` -- not suppressed,
    not zero -- when this tenant has no `SessionLineEdit` rows for a model."""
    tenant = make_tenant("acme-model-compare-no-lines")
    user = make_user("dev@acme-model-compare-no-lines.example")
    make_member(user, tenant, Role.MEMBER)

    row = _row(
        edited_lines=_metric(None),
        cost_per_edited_line=_metric(None, "usd_micros", estimated=True),
    )
    monkeypatch.setattr(
        views_module.queries,
        "model_compare",
        lambda window: {"results": [row], "min_requests": 20, "folded_models": 0},
    )

    client.force_login(user)
    response = client.get(f"/api/v1/orgs/{tenant.slug}/model-compare")

    body = response.json()["results"][0]
    assert body["edited_lines"]["value"] is None
    assert body["edited_lines"]["suppressed"] is False
    assert body["cost_per_edited_line"]["value"] is None
