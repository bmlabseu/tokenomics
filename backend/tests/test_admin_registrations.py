"""Django admin: the only tool for touching a customer's data besides a shell.

Registration is easy to get subtly wrong -- a missing search_fields breaks
autocomplete_fields on a *different* model's admin, a bad fieldset 500s the
change form only when you open a real object. This hits every registered
model's changelist and one real object's change form as a superuser, which is
the cheapest way to catch either.
"""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.urls import reverse

from accounts.invites import Invitation
from accounts.models import Membership, ReadApiKey, TenantDomain, User
from tenants.models import Developer, IngestKey, Team, Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def superuser(make_user):
    user = make_user("root@tokenomics.example")
    user.is_staff = True
    user.is_superuser = True
    user.save()
    return user


@pytest.fixture
def as_superuser(client, superuser):
    client.force_login(superuser)
    return client


MODELS = [
    User,
    Membership,
    TenantDomain,
    ReadApiKey,
    Invitation,
    Tenant,
    IngestKey,
    Team,
    Developer,
]


@pytest.mark.parametrize("model", MODELS, ids=[m.__name__ for m in MODELS])
def test_every_model_is_registered(model):
    assert model in admin.site._registry


@pytest.mark.parametrize("model", MODELS, ids=[m.__name__ for m in MODELS])
def test_the_changelist_loads(as_superuser, model):
    opts = model._meta
    url = reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist")

    response = as_superuser.get(url)

    assert response.status_code == 200


def test_a_tenants_change_form_loads_with_its_policy_inline(as_superuser, tenant_a):
    """The one non-trivial admin page: DataPolicyInline on TenantAdmin."""
    url = reverse("admin:tenants_tenant_change", args=[tenant_a.pk])

    response = as_superuser.get(url)

    assert response.status_code == 200
    assert b"reporting_granularity" in response.content
