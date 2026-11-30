"""A tenant is never born without a data policy.

`analytics.views` reads `tenant.policy` on every request, so a tenant missing
one returns 500 from every analytics endpoint. Only two management commands
ever created the row, which meant a tenant made through the Django admin -- or
by any signup flow -- was broken from the moment it existed, and the failure
surfaced as a server error on the dashboard rather than anywhere near its cause.
"""

from __future__ import annotations

import pytest

from tenants.models import DataPolicy, Tenant

pytestmark = pytest.mark.django_db


def test_creating_a_tenant_creates_its_policy():
    tenant = Tenant.objects.create(slug="fresh", name="Fresh")

    assert tenant.policy is not None


def test_the_default_posture_is_the_privacy_safe_one():
    """Defaults are what an EU works council would agree to.

    A tenant that wants individual reporting says so; it is not the fallback.
    """
    tenant = Tenant.objects.create(slug="council", name="Council")

    assert tenant.policy.reporting_granularity == DataPolicy.Granularity.TEAM_ONLY
    assert tenant.policy.min_group_size == 5
    assert tenant.policy.collect_line_attribution is False
    assert tenant.policy.collect_prompts is False


def test_a_second_save_does_not_replace_the_policy():
    """The signal must not undo an admin's configuration on any later write."""
    tenant = Tenant.objects.create(slug="stable", name="Stable")
    tenant.policy.reporting_granularity = DataPolicy.Granularity.INDIVIDUAL
    tenant.policy.min_group_size = 1
    tenant.policy.save()

    tenant.name = "Stable Renamed"
    tenant.save()

    tenant.refresh_from_db()
    assert tenant.policy.reporting_granularity == DataPolicy.Granularity.INDIVIDUAL
    assert tenant.policy.min_group_size == 1
    assert DataPolicy.objects.filter(tenant=tenant).count() == 1


def test_a_command_that_creates_its_own_policy_still_works():
    """get_or_create keeps this idempotent for callers that predate the signal."""
    tenant = Tenant.objects.create(slug="seeded", name="Seeded")
    _, created = DataPolicy.objects.get_or_create(tenant=tenant)

    assert created is False
    assert DataPolicy.objects.filter(tenant=tenant).count() == 1


def test_a_solo_tenant_gets_individual_reporting_with_no_floor():
    """The organisation defaults would suppress a solo founder's own data.

    One developer is a group of one, below the default floor of five, so the
    founder's dashboard would show nothing on their own screen. Asked at
    signup rather than inferred from member count -- an organisation that
    happens to have one member so far must not be misclassified the moment a
    second person joins.
    """
    tenant = Tenant.objects.create(slug="founder", name="Founder", shape=Tenant.Shape.SOLO)

    assert tenant.policy.reporting_granularity == DataPolicy.Granularity.INDIVIDUAL
    assert tenant.policy.min_group_size == 1


def test_an_organisation_tenant_keeps_the_eu_safe_default():
    tenant = Tenant.objects.create(slug="corp", name="Corp", shape=Tenant.Shape.ORGANISATION)

    assert tenant.policy.reporting_granularity == DataPolicy.Granularity.TEAM_ONLY
    assert tenant.policy.min_group_size == 5


def test_a_tenant_with_no_shape_also_keeps_the_safe_default():
    """Every tenant made before this field existed has a blank shape.

    They must not be silently reclassified as solo just because the field is
    empty -- that would widen individual reporting for existing customers
    without anyone deciding to.
    """
    tenant = Tenant.objects.create(slug="legacy", name="Legacy")

    assert tenant.shape == ""
    assert tenant.policy.reporting_granularity == DataPolicy.Granularity.TEAM_ONLY
