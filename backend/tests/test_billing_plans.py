"""Plans come from the vendor, not from inference.

Anthropic's Claude Code report states customer_type per actor per day, which is
a better answer than anything we could infer: a quiet month on a seat and a
quiet month on metered billing look identical from the outside.
"""

from __future__ import annotations

import pytest

from identity import plans
from tenants.models import Developer, DeveloperIdentity, Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant(db):
    t = Tenant.objects.create(slug="acme", name="Acme")
    return t


@pytest.fixture
def developer(tenant):
    d = Developer.objects.create(tenant=tenant, display_name="Dev One")
    DeveloperIdentity.objects.create(
        tenant=tenant,
        developer=d,
        kind=DeveloperIdentity.Kind.ANTHROPIC_EMAIL,
        value="dev@example.test",
        confirmed=True,
    )
    return d


def test_a_subscription_customer_is_recorded_as_a_seat(tenant, developer):
    assert plans.record_plan(tenant.pk, "dev@example.test", "subscription", "team")

    developer.refresh_from_db()
    assert developer.billing_mode == "subscription"
    assert developer.billing_plan == "team"
    assert developer.billing_observed_at is not None


def test_an_api_customer_is_metered(tenant, developer):
    plans.record_plan(tenant.pk, "dev@example.test", "api")

    developer.refresh_from_db()
    assert developer.billing_mode == "metered"


def test_an_unrecognised_customer_type_is_left_alone(tenant, developer):
    """Defaulting to metered would report money that may never be charged."""
    assert not plans.record_plan(tenant.pk, "dev@example.test", "something-new")

    developer.refresh_from_db()
    assert developer.billing_mode == "unknown"


def test_matching_is_case_insensitive(tenant, developer):
    assert plans.record_plan(tenant.pk, "DEV@Example.TEST", "subscription", "enterprise")

    developer.refresh_from_db()
    assert developer.billing_mode == "subscription"


def test_an_unresolved_address_creates_nobody(tenant):
    """Resolution owns developer creation; inventing one here would duplicate."""
    assert not plans.record_plan(tenant.pk, "stranger@example.test", "subscription")
    assert Developer.objects.filter(tenant=tenant).count() == 0


def test_an_api_key_actor_is_skipped(tenant, developer):
    """A key is not a person and has no seat."""
    changed = plans.record_from_claude_code(
        tenant.pk,
        [{"actor": {"type": "api_actor", "api_key_name": "ci"}, "customer_type": "subscription"}],
    )

    assert changed == 0
    developer.refresh_from_db()
    assert developer.billing_mode == "unknown"


def test_a_report_page_records_every_person(tenant, developer):
    changed = plans.record_from_claude_code(
        tenant.pk,
        [
            {
                "actor": {"type": "user_actor", "email_address": "dev@example.test"},
                "customer_type": "subscription",
                "subscription_type": "team",
            }
        ],
    )

    assert changed == 1
    developer.refresh_from_db()
    assert developer.billing_mode == "subscription"
