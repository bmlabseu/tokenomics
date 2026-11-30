"""provision_tenant: the design-partner path before self-serve exists.

Same underlying function as SignupView (tenants.provisioning.provision), so
this is deliberately thin -- it is mostly about the CLI's own guardrails, not
re-testing provisioning logic already covered by test_signup.py and
test_tenant_bootstrap.py.
"""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from accounts.models import Membership, Role, User
from tenants.models import Tenant

pytestmark = pytest.mark.django_db


def provision(**kwargs):
    defaults = {
        "slug": "acme",
        "name": "Acme, Inc",
        "shape": "organisation",
        "owner_email": "cto@acme.example",
    }
    defaults.update(kwargs)
    out = StringIO()
    call_command("provision_tenant", stdout=out, **defaults)
    return out.getvalue()


def test_creates_a_tenant_and_an_owner():
    output = provision()

    tenant = Tenant.objects.get(slug="acme")
    membership = Membership.objects.get(tenant=tenant)
    assert membership.user.email == "cto@acme.example"
    assert membership.role == Role.OWNER
    assert membership.source == Membership.Source.MANUAL
    assert "Password (shown once)" in output


def test_the_generated_password_is_usable():
    output = provision()
    password = output.split("Password (shown once): ")[1].strip()

    user = User.objects.get(email="cto@acme.example")
    assert user.check_password(password)


def test_a_duplicate_slug_is_refused():
    provision()
    with pytest.raises(CommandError, match="already in use"):
        provision(slug="acme", owner_email="someone-else@acme.example")


def test_an_existing_email_is_refused_without_attach():
    provision()
    with pytest.raises(CommandError, match="already has an account"):
        provision(slug="acme-2", name="Acme Two", owner_email="cto@acme.example")


def test_attach_adds_a_second_tenant_to_the_same_person():
    provision()
    provision(
        slug="acme-2",
        name="Acme Two",
        owner_email="cto@acme.example",
        attach=True,
    )

    user = User.objects.get(email="cto@acme.example")
    assert Membership.objects.filter(user=user).count() == 2


def test_attach_does_not_touch_the_existing_password():
    provision()
    user_before = User.objects.get(email="cto@acme.example")
    hash_before = user_before.password

    provision(slug="acme-2", name="Acme Two", owner_email="cto@acme.example", attach=True)

    user_after = User.objects.get(email="cto@acme.example")
    assert user_after.password == hash_before


def test_a_solo_shape_writes_individual_reporting():
    provision(slug="founder", name="Founder", shape="solo", owner_email="me@me.example")

    tenant = Tenant.objects.get(slug="founder")
    assert tenant.policy.reporting_granularity == "individual"
    assert tenant.policy.min_group_size == 1
