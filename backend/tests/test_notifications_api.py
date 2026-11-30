"""Notification targets, budget rules, delivery signing and the audit trail.

Everything here that does not need a real ClickHouse -- the ClickHouse-backed
claims (digest suppression, budget firing) live in
test_notifications_clickhouse.py, following the same split as the rest of the
suite (mocking ClickHouse gives false confidence about the things that break).
"""

from __future__ import annotations

import json

import pytest
from django.utils import timezone

from accounts.models import Role
from audit.models import AuditEvent
from notifications import delivery
from notifications.models import BudgetRule, Notification, NotificationTarget

pytestmark = pytest.mark.django_db

TARGETS = "/api/v1/orgs/acme/settings/notifications/targets"
BUDGETS = "/api/v1/orgs/acme/settings/notifications/budgets"
LOG = "/api/v1/orgs/acme/settings/notifications/log"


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


def test_an_admin_can_create_and_list_an_email_target(client, tenant_a, admin):
    response = client.post(
        TARGETS,
        {"kind": "email", "address": "oncall@acme.example"},
        content_type="application/json",
    )
    assert response.status_code == 201
    assert response.json()["kind"] == "email"
    assert response.json()["address"] == "oncall@acme.example"

    listed = client.get(TARGETS).json()["targets"]
    assert len(listed) == 1


def test_a_plain_member_cannot_create_a_target(client, tenant_a, member):
    response = client.post(
        TARGETS, {"kind": "email", "address": "x@acme.example"}, content_type="application/json"
    )
    assert response.status_code == 403


def test_creating_a_target_is_audited_and_never_stores_the_secret_in_the_trail(
    client, tenant_a, admin, settings
):
    from cryptography.fernet import Fernet

    settings.CRYPTOGRAPHY_KEYS = [Fernet.generate_key().decode()]
    response = client.post(
        TARGETS,
        {
            "kind": "webhook",
            "address": "https://hooks.example/tokenomics",
            "secret": "sh-very-secret",
        },
        content_type="application/json",
    )
    assert response.status_code == 201

    event = AuditEvent.objects.get(tenant=tenant_a, action="notification_target.created")
    assert event.after["address"] == "https://hooks.example/tokenomics"
    assert "sh-very-secret" not in json.dumps(event.after)


def test_a_webhook_address_must_be_http(client, tenant_a, admin):
    response = client.post(
        TARGETS, {"kind": "webhook", "address": "not-a-url"}, content_type="application/json"
    )
    assert response.status_code == 400


def test_deleting_a_target_is_audited_and_removes_it(client, tenant_a, admin):
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="gone@acme.example"
    )
    response = client.delete(f"{TARGETS}/{target.pk}")
    assert response.status_code == 204
    assert not NotificationTarget.objects.filter(pk=target.pk).exists()
    assert AuditEvent.objects.filter(tenant=tenant_a, action="notification_target.deleted").exists()


def test_a_stored_webhook_secret_round_trips_through_encryption(settings, tenant_a):
    from cryptography.fernet import Fernet

    settings.CRYPTOGRAPHY_KEYS = [Fernet.generate_key().decode()]
    target = NotificationTarget(
        tenant=tenant_a, kind=NotificationTarget.Kind.WEBHOOK, address="https://hooks.example/x"
    )
    target.set_secret("top-secret")
    target.save()

    reloaded = NotificationTarget.objects.get(pk=target.pk)
    assert reloaded.get_secret() == "top-secret"
    # The column itself must never carry the plaintext.
    assert b"top-secret" not in bytes(reloaded.secret_encrypted)


def test_creating_a_budget_rule_requires_an_existing_target(client, tenant_a, admin):
    response = client.post(
        BUDGETS,
        {
            "scope_kind": "org",
            "scope_key": "",
            "window": "month",
            "threshold_usd_micros": 100_000_000,
            "target": 999,
            "enabled": True,
        },
        content_type="application/json",
    )
    assert response.status_code == 400


def test_creating_a_budget_rule_for_a_non_org_scope_requires_a_scope_key(client, tenant_a, admin):
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="a@acme.example"
    )
    response = client.post(
        BUDGETS,
        {
            "scope_kind": "team",
            "scope_key": "",
            "window": "week",
            "threshold_usd_micros": 1,
            "target": target.pk,
            "enabled": True,
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "scope_key" in response.json()


def test_a_budget_rule_can_be_created_patched_and_deleted(client, tenant_a, admin):
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="a@acme.example"
    )
    created = client.post(
        BUDGETS,
        {
            "scope_kind": "org",
            "scope_key": "",
            "window": "month",
            "threshold_usd_micros": 50_000_000,
            "target": target.pk,
            "enabled": True,
        },
        content_type="application/json",
    ).json()
    rule_id = created["id"]

    patched = client.patch(
        f"{BUDGETS}/{rule_id}",
        {"threshold_usd_micros": 75_000_000},
        content_type="application/json",
    )
    assert patched.status_code == 200
    assert patched.json()["threshold_usd_micros"] == 75_000_000
    assert AuditEvent.objects.filter(tenant=tenant_a, action="budget_rule.updated").exists()

    deleted = client.delete(f"{BUDGETS}/{rule_id}")
    assert deleted.status_code == 204
    assert not BudgetRule.objects.filter(pk=rule_id).exists()


def test_the_test_endpoint_sends_without_touching_last_fired_at(
    client, tenant_a, admin, mailoutbox
):
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="a@acme.example"
    )
    rule = BudgetRule.objects.create(
        tenant=tenant_a,
        scope_kind=BudgetRule.ScopeKind.ORG,
        window=BudgetRule.Window.MONTH,
        threshold_usd_micros=1,
        target=target,
    )
    response = client.post(f"{BUDGETS}/{rule.pk}/test")
    assert response.status_code == 200
    assert response.json()["success"] is True

    rule.refresh_from_db()
    assert rule.last_fired_at is None
    assert Notification.objects.filter(tenant=tenant_a, kind=Notification.Kind.TEST).exists()
    assert len(mailoutbox) == 1


def test_the_log_is_keyset_paginated_newest_first(client, tenant_a, admin):
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="a@acme.example"
    )
    for i in range(3):
        Notification.objects.create(
            tenant=tenant_a,
            target=target,
            target_label=f"email:a{i}@acme.example",
            kind=Notification.Kind.TEST,
            payload_digest="x" * 64,
        )

    response = client.get(LOG, {"limit": 2})
    body = response.json()
    assert len(body["events"]) == 2
    assert body["next_before"] is not None

    remainder = client.get(LOG, {"limit": 2, "before": body["next_before"]}).json()
    assert len(remainder["events"]) == 1


def test_the_log_never_leaks_across_tenants(client, tenant_a, tenant_b, admin):
    target_b = NotificationTarget.objects.create(
        tenant=tenant_b, kind=NotificationTarget.Kind.EMAIL, address="b@globex.example"
    )
    Notification.objects.create(
        tenant=tenant_b,
        target=target_b,
        target_label="email:b@globex.example",
        kind=Notification.Kind.TEST,
        payload_digest="y" * 64,
    )
    response = client.get(LOG)
    assert response.json()["events"] == []


def test_a_deleted_target_survives_in_the_log_by_its_label(tenant_a):
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="ghost@acme.example"
    )
    notification = delivery.deliver(target, "subject", "body", kind=Notification.Kind.TEST)
    target.delete()

    notification.refresh_from_db()
    assert notification.target_id is None
    assert notification.target_label == "email:ghost@acme.example"


def test_notification_rows_are_append_only(tenant_a):
    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="a@acme.example"
    )
    notification = delivery.deliver(target, "s", "b", kind=Notification.Kind.TEST)

    from notifications.models import Immutable

    notification.success = False
    with pytest.raises(Immutable):
        notification.save()
    with pytest.raises(Immutable):
        notification.delete()


def test_webhook_signature_is_hmac_sha256_over_timestamp_and_body():
    body = b'{"subject": "hi"}'
    sig = delivery.sign("my-secret", "1700000000", body)

    import hashlib
    import hmac

    expected = hmac.new(b"my-secret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert sig == expected


def test_delivering_a_webhook_signs_the_request(tenant_a, monkeypatch, settings):
    from cryptography.fernet import Fernet

    settings.CRYPTOGRAPHY_KEYS = [Fernet.generate_key().decode()]
    captured = {}

    def fake_post(url, content, headers, timeout):
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = content

        class Resp:
            status_code = 200

        return Resp()

    monkeypatch.setattr(delivery.httpx, "post", fake_post)

    target = NotificationTarget(
        tenant=tenant_a, kind=NotificationTarget.Kind.WEBHOOK, address="https://hooks.example/x"
    )
    target.set_secret("wh-secret")
    target.save()

    notification = delivery.deliver(target, "Subject", "Body", kind=Notification.Kind.TEST)

    assert notification.success is True
    assert "X-Tokenomics-Signature" in captured["headers"]
    header = captured["headers"]["X-Tokenomics-Signature"]
    assert header.startswith("t=")
    ts = header.split(",")[0].removeprefix("t=")
    expected_sig = delivery.sign("wh-secret", ts, captured["body"])
    assert f"v1={expected_sig}" in header


def test_a_webhook_delivery_retries_on_5xx_then_gives_up(tenant_a, monkeypatch):
    calls = []

    def fake_post(url, content, headers, timeout):
        calls.append(1)

        class Resp:
            status_code = 503

        return Resp()

    monkeypatch.setattr(delivery.httpx, "post", fake_post)
    monkeypatch.setattr(delivery.time, "sleep", lambda _: None)

    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.WEBHOOK, address="https://hooks.example/x"
    )
    notification = delivery.deliver(target, "s", "b", kind=Notification.Kind.TEST)

    assert notification.success is False
    assert len(calls) == delivery.MAX_ATTEMPTS
    assert "failed after" in notification.error


def test_a_slack_target_posts_a_text_payload(tenant_a, monkeypatch):
    captured = {}

    def fake_post(url, content, headers, timeout):
        captured["body"] = json.loads(content)

        class Resp:
            status_code = 200

        return Resp()

    monkeypatch.setattr(delivery.httpx, "post", fake_post)

    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.SLACK, address="https://hooks.slack.com/x"
    )
    delivery.deliver(target, "Alert", "Something happened", kind=Notification.Kind.TEST)

    assert "Alert" in captured["body"]["text"]
    assert "Something happened" in captured["body"]["text"]


def test_a_budget_rule_reports_scope_kind_and_window_choices():
    """Guards against a silent rename of the vocabulary the API validates."""
    assert set(BudgetRule.ScopeKind.values) == {"org", "team", "repo", "developer"}
    assert set(BudgetRule.Window.values) == {"day", "week", "month"}


def test_has_fired_this_window_is_false_before_any_firing(tenant_a):
    from notifications import budgets

    target = NotificationTarget.objects.create(
        tenant=tenant_a, kind=NotificationTarget.Kind.EMAIL, address="a@acme.example"
    )
    rule = BudgetRule.objects.create(
        tenant=tenant_a,
        scope_kind=BudgetRule.ScopeKind.ORG,
        window=BudgetRule.Window.DAY,
        threshold_usd_micros=1,
        target=target,
    )
    assert budgets.has_fired_this_window(rule) is False

    rule.last_fired_at = timezone.now()
    assert budgets.has_fired_this_window(rule) is True
