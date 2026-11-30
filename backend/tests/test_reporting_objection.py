"""The reporting objection endpoints -- the GDPR objection/erasure right,
reachable without Django admin.

`Developer.excluded_from_reporting` already governs what the analytics layer
shows (`analytics.queries.withheld_developer_ids`). These endpoints are just
the write path an admin or the developer themselves can now reach over HTTP;
this file proves the write happens, is scoped correctly, and that its effect
on the analytics query layer is real -- not that the query layer itself
behaves, which `test_reporting_objections.py` already covers.
"""

from __future__ import annotations

import pytest

from accounts.models import Role
from analytics.queries import withheld_developer_ids
from tenants.models import Developer, DeveloperIdentity

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    return user


@pytest.fixture
def plain_member(make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    return user


@pytest.fixture
def developer(tenant_a):
    return Developer.objects.create(tenant=tenant_a, display_name="Ada")


def reporting_url(developer_id: int) -> str:
    return f"/api/v1/orgs/acme/settings/developers/{developer_id}/reporting"


MY_REPORTING_URL = "/api/v1/orgs/acme/settings/me/reporting"


# ---------------------------------------------------------------------------
# 1. An admin sets a developer's objection.
# ---------------------------------------------------------------------------


def test_admin_sets_a_developers_objection(client, tenant_a, owner, developer):
    client.force_login(owner)

    response = client.patch(
        reporting_url(developer.pk),
        {"excluded_from_reporting": True},
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": developer.pk,
        "display_name": "Ada",
        "excluded_from_reporting": True,
    }
    developer.refresh_from_db()
    assert developer.excluded_from_reporting is True


# ---------------------------------------------------------------------------
# 2. A plain member cannot touch someone else's row.
# ---------------------------------------------------------------------------


def test_plain_member_forbidden_on_the_developer_endpoint(
    client, tenant_a, plain_member, developer
):
    client.force_login(plain_member)

    response = client.patch(
        reporting_url(developer.pk),
        {"excluded_from_reporting": True},
        content_type="application/json",
    )

    assert response.status_code == 403
    developer.refresh_from_db()
    assert developer.excluded_from_reporting is False


# ---------------------------------------------------------------------------
# 3. A developer sets their own; a user with no linked developer gets 404.
# ---------------------------------------------------------------------------


def test_a_linked_member_sets_their_own_objection(client, tenant_a, plain_member, developer):
    DeveloperIdentity.objects.create(
        tenant=tenant_a,
        developer=developer,
        kind=DeveloperIdentity.Kind.GIT_EMAIL,
        value="member@acme.example",
    )
    plain_member.developer = developer
    plain_member.save(update_fields=["developer"])

    client.force_login(plain_member)

    response = client.patch(
        MY_REPORTING_URL, {"excluded_from_reporting": True}, content_type="application/json"
    )

    assert response.status_code == 200
    assert response.json()["excluded_from_reporting"] is True
    developer.refresh_from_db()
    assert developer.excluded_from_reporting is True

    # Withdrawing the objection is the same person's right.
    response = client.patch(
        MY_REPORTING_URL, {"excluded_from_reporting": False}, content_type="application/json"
    )
    assert response.status_code == 200
    developer.refresh_from_db()
    assert developer.excluded_from_reporting is False


def test_unlinked_member_gets_404_on_my_reporting(client, tenant_a, plain_member):
    client.force_login(plain_member)

    response = client.patch(
        MY_REPORTING_URL, {"excluded_from_reporting": True}, content_type="application/json"
    )

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 4. Foreign tenant: a member of B addressing A's developer id gets 404.
# ---------------------------------------------------------------------------


def test_foreign_tenant_member_gets_404(client, tenant_a, user_b, developer):
    client.force_login(user_b)

    response = client.patch(
        reporting_url(developer.pk),
        {"excluded_from_reporting": True},
        content_type="application/json",
    )

    assert response.status_code == 404
    developer.refresh_from_db()
    assert developer.excluded_from_reporting is False


# ---------------------------------------------------------------------------
# 5. After exclusion, the analytics query layer withholds the developer.
# ---------------------------------------------------------------------------


def test_after_exclusion_the_developer_is_withheld_from_analytics(
    client, tenant_a, owner, developer
):
    client.force_login(owner)
    assert str(developer.pk) not in withheld_developer_ids(str(tenant_a.pk))

    response = client.patch(
        reporting_url(developer.pk),
        {"excluded_from_reporting": True},
        content_type="application/json",
    )

    assert response.status_code == 200
    assert str(developer.pk) in withheld_developer_ids(str(tenant_a.pk))


# ---------------------------------------------------------------------------
# The isolation sweep picks up both routes automatically
# (backend/tests/test_tenant_isolation.py); nothing further needed here.
# ---------------------------------------------------------------------------
