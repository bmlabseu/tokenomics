"""The recommendations API: listing, status transitions, the test-fire
endpoint, and the audit/append-only guarantees around all three.

No ClickHouse needed here -- `Recommendation` rows are seeded directly through
the Postgres model, the same split `test_notifications_api.py` draws between
this file and its `_clickhouse` counterpart.
"""

from __future__ import annotations

from datetime import date

import pytest

from accounts.models import Role
from audit.models import AuditEvent
from notifications.models import NotificationTarget
from recommendations.models import Immutable, Recommendation, RecommendationEvent

pytestmark = pytest.mark.django_db

LIST_URL = "/api/v1/orgs/acme/recommendations/"


def _status_url(rec_id: int) -> str:
    return f"{LIST_URL}{rec_id}/status"


def _test_url(rec_id: int) -> str:
    return f"{LIST_URL}{rec_id}/test"


@pytest.fixture
def admin(client, make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    client.force_login(user)
    return user


@pytest.fixture
def member(client, make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    client.force_login(user)
    return user


def _make_recommendation(tenant, **overrides) -> Recommendation:
    defaults = {
        "tenant": tenant,
        "kind": Recommendation.Kind.CACHE_BLOAT,
        "subject_kind": Recommendation.SubjectKind.TEAM,
        "subject_key": "platform",
        "window_start": date(2026, 6, 1),
        "window_end": date(2026, 6, 30),
        "basis": Recommendation.Basis.ESTIMATED,
        "estimated_savings_micros": 1_000_000,
        "evidence": {"note": "test fixture"},
        "status": Recommendation.Status.OPEN,
        "fingerprint": "fingerprint-" + overrides.get("subject_key", "platform"),
    }
    defaults.update(overrides)
    return Recommendation.objects.create(**defaults)


def test_list_returns_summary_and_metric_envelopes(client, tenant_a, admin):
    _make_recommendation(
        tenant_a,
        kind=Recommendation.Kind.CACHE_BLOAT,
        basis=Recommendation.Basis.ESTIMATED,
        fingerprint="fp-1",
    )
    _make_recommendation(
        tenant_a,
        kind=Recommendation.Kind.IDLE_SEATS,
        subject_kind=Recommendation.SubjectKind.SEAT,
        subject_key="",
        basis=Recommendation.Basis.MEASURED,
        fingerprint="fp-2",
    )

    response = client.get(LIST_URL)
    assert response.status_code == 200
    body = response.json()

    assert body["summary"] == {"measured": 1, "estimated": 1}
    assert len(body["recommendations"]) == 2
    for row in body["recommendations"]:
        savings = row["estimated_savings"]
        assert set(savings) == {"value", "unit", "attribution", "estimated", "suppressed"}
        assert savings["unit"] == "usd_micros"
        assert row["realized_savings"] is None


def test_list_excludes_dismissed_recommendations_from_summary_and_results(client, tenant_a, admin):
    _make_recommendation(tenant_a, status=Recommendation.Status.OPEN, fingerprint="fp-open")
    _make_recommendation(
        tenant_a, status=Recommendation.Status.DISMISSED, fingerprint="fp-dismissed"
    )

    body = client.get(LIST_URL).json()
    assert len(body["recommendations"]) == 1
    assert body["recommendations"][0]["status"] == "open"


def test_list_never_carries_a_developer_grain_subject(client, tenant_a, admin):
    """Grain check at the wire boundary: `subject_kind` only ever comes from
    `Recommendation.SubjectKind`, which has no `developer` member at all."""
    _make_recommendation(tenant_a, fingerprint="fp-grain")
    body = client.get(LIST_URL).json()
    for row in body["recommendations"]:
        assert row["subject_kind"] in {"org", "team", "repo", "model", "seat"}


def test_a_plain_member_can_read_the_list(client, tenant_a, member):
    """The panel itself is open -- only status changes and test-fire are
    admin-gated (CLAUDE.md: gate operational surface, not the measurement)."""
    _make_recommendation(tenant_a, fingerprint="fp-read")
    response = client.get(LIST_URL)
    assert response.status_code == 200


def test_an_admin_can_acknowledge_a_recommendation(client, tenant_a, admin):
    rec = _make_recommendation(tenant_a, fingerprint="fp-ack")

    response = client.post(
        _status_url(rec.pk), {"status": "acknowledged"}, content_type="application/json"
    )
    assert response.status_code == 200
    assert response.json()["status"] == "acknowledged"

    rec.refresh_from_db()
    assert rec.status == Recommendation.Status.ACKNOWLEDGED


def test_a_plain_member_cannot_change_status(client, tenant_a, member):
    rec = _make_recommendation(tenant_a, fingerprint="fp-forbidden")
    response = client.post(
        _status_url(rec.pk), {"status": "dismissed"}, content_type="application/json"
    )
    assert response.status_code == 403


def test_status_change_is_audited_and_appends_an_immutable_event(client, tenant_a, admin):
    rec = _make_recommendation(tenant_a, fingerprint="fp-audit")

    response = client.post(
        _status_url(rec.pk), {"status": "dismissed"}, content_type="application/json"
    )
    assert response.status_code == 200

    event = AuditEvent.objects.get(tenant=tenant_a, action="recommendation.status_changed")
    assert event.before == {"status": "open"}
    assert event.after == {"status": "dismissed"}

    transitions = RecommendationEvent.objects.filter(recommendation=rec)
    assert transitions.filter(
        kind=RecommendationEvent.Kind.STATUS_CHANGED, from_value="open", to_value="dismissed"
    ).exists()

    row = transitions.first()
    with pytest.raises(Immutable):
        row.to_value = "open"
        row.save()
    with pytest.raises(Immutable):
        row.delete()


def test_status_rejects_informational_as_a_client_supplied_value(client, tenant_a, admin):
    """`informational` is a detector's own terminal state, never a value an
    admin can set through this endpoint."""
    rec = _make_recommendation(tenant_a, fingerprint="fp-informational")
    response = client.post(
        _status_url(rec.pk), {"status": "informational"}, content_type="application/json"
    )
    assert response.status_code == 400


def test_status_change_404s_for_a_recommendation_id_in_another_tenant(
    client, tenant_a, tenant_b, admin
):
    foreign = _make_recommendation(tenant_b, fingerprint="fp-foreign")
    response = client.post(
        _status_url(foreign.pk), {"status": "dismissed"}, content_type="application/json"
    )
    assert response.status_code == 404


def test_the_test_endpoint_sends_without_touching_the_recommendation(client, tenant_a, admin):
    rec = _make_recommendation(tenant_a, fingerprint="fp-test-fire")
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="oncall@acme.example"
    )

    response = client.post(
        _test_url(rec.pk), {"target": target.pk}, content_type="application/json"
    )
    assert response.status_code == 200
    assert response.json()["success"] is True

    rec.refresh_from_db()
    assert rec.status == Recommendation.Status.OPEN
    assert rec.verdict == Recommendation.Verdict.PENDING
    assert not RecommendationEvent.objects.filter(recommendation=rec).exists()


def test_the_test_endpoint_requires_an_existing_target(client, tenant_a, admin):
    rec = _make_recommendation(tenant_a, fingerprint="fp-test-missing-target")
    response = client.post(_test_url(rec.pk), {"target": 999}, content_type="application/json")
    assert response.status_code == 400


def test_recommendation_events_are_append_only(tenant_a):
    rec = _make_recommendation(tenant_a, fingerprint="fp-immutable")
    event = RecommendationEvent.objects.create(
        tenant=tenant_a,
        recommendation=rec,
        kind=RecommendationEvent.Kind.CREATED,
        to_value="open",
    )

    with pytest.raises(Immutable):
        event.to_value = "dismissed"
        event.save()

    with pytest.raises(Immutable):
        event.delete()
