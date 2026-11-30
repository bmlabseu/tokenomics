"""Recommendation delivery: the feature gate, the `Notification.Kind`, and
the weekly beat task's own selection logic.

Uses the locmem email backend `config.settings.test` already wires up, the
same way `notifications`'s own digest tests would -- no need to mock
`notifications.delivery` itself, since `common.mail.send` never raises and
records what it sent to `django.core.mail.outbox`.
"""

from __future__ import annotations

from datetime import date, timedelta

import features
import pytest
from django.core import mail

from notifications.models import Notification, NotificationTarget
from recommendations.models import Recommendation
from recommendations.tasks import deliver_new_recommendations

pytestmark = pytest.mark.django_db


def _target(tenant) -> NotificationTarget:
    return NotificationTarget.objects.create(
        tenant=tenant, kind=NotificationTarget.Kind.EMAIL, address="oncall@acme.example"
    )


def _recommendation(tenant, **overrides) -> Recommendation:
    defaults = {
        "tenant": tenant,
        "kind": Recommendation.Kind.CACHE_BLOAT,
        "subject_kind": Recommendation.SubjectKind.TEAM,
        "subject_key": "platform",
        "window_start": date(2026, 6, 1),
        "window_end": date(2026, 6, 30),
        "basis": Recommendation.Basis.ESTIMATED,
        "estimated_savings_micros": 1_000_000,
        "evidence": {},
        "status": Recommendation.Status.OPEN,
        "fingerprint": overrides.pop("fingerprint", "fp-delivery"),
    }
    defaults.update(overrides)
    return Recommendation.objects.create(**defaults)


def test_notification_kind_includes_recommendation():
    assert Notification.Kind.RECOMMENDATION == "recommendation"
    assert ("recommendation", "Recommendation digest") in Notification.Kind.choices


def test_delivery_is_gated_by_the_recommendations_flag(tenant_a, settings):
    settings.TOKENOMICS_FEATURES = {
        **settings.TOKENOMICS_FEATURES,
        "organizations:recommendations": False,
    }
    _target(tenant_a)
    _recommendation(tenant_a)

    sent = deliver_new_recommendations()

    assert sent == 0
    assert len(mail.outbox) == 0


def test_delivery_sends_when_flag_is_on_target_exists_and_something_is_new(tenant_a):
    assert features.has("organizations:recommendations", tenant_a)
    _target(tenant_a)
    rec = _recommendation(tenant_a)

    sent = deliver_new_recommendations()

    assert sent == 1
    assert len(mail.outbox) == 1
    assert tenant_a.name in mail.outbox[0].subject
    assert rec.get_kind_display() in mail.outbox[0].body


def test_delivery_skips_a_tenant_with_no_target(tenant_a):
    _recommendation(tenant_a)
    assert deliver_new_recommendations() == 0
    assert len(mail.outbox) == 0


def test_delivery_skips_a_tenant_with_only_dismissed_recommendations(tenant_a):
    _target(tenant_a)
    _recommendation(tenant_a, status=Recommendation.Status.DISMISSED)

    assert deliver_new_recommendations() == 0
    assert len(mail.outbox) == 0


def test_delivery_ignores_a_recommendation_older_than_the_lookback(tenant_a):
    from django.utils import timezone

    _target(tenant_a)
    rec = _recommendation(tenant_a)
    stale = timezone.now() - timedelta(days=30)
    Recommendation.objects.filter(pk=rec.pk).update(created_at=stale)

    assert deliver_new_recommendations() == 0
    assert len(mail.outbox) == 0


def test_delivery_uses_the_recommendation_kind_not_digest(tenant_a):
    from notifications.models import Notification as NotificationModel

    _target(tenant_a)
    _recommendation(tenant_a)

    deliver_new_recommendations()

    logged = NotificationModel.objects.get(tenant=tenant_a)
    assert logged.kind == NotificationModel.Kind.RECOMMENDATION


def test_recommendations_flag_defaults_to_on_in_open_core(settings):
    assert settings.TOKENOMICS_FEATURES["organizations:recommendations"] is True
