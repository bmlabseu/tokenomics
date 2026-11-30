"""The organisation's own data policy, over HTTP.

Readable by any member -- this is configuration about the organisation, not
personal data about one, and someone whose own numbers are suppressed
deserves to see why. Writable only by the owner: `Membership.can_change_policy`
draws the same line everywhere else it matters, and this is the first
endpoint that gives IsTenantOwner an actual caller.
"""

from __future__ import annotations

import pytest

from accounts.models import Role
from tenants.models import DataPolicy

pytestmark = pytest.mark.django_db

POLICY_URL = "/api/v1/orgs/acme/settings/policy"


@pytest.fixture
def owner(make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    return user


@pytest.fixture
def admin(make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    return user


@pytest.fixture
def member(make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    return user


def test_any_member_can_read_the_policy(client, tenant_a, member):
    client.force_login(member)

    response = client.get(POLICY_URL)

    assert response.status_code == 200
    body = response.json()
    assert body["reporting_granularity"] == DataPolicy.Granularity.TEAM_ONLY
    assert body["min_group_size"] == 5


def test_an_admin_can_read_but_not_write(client, tenant_a, admin):
    client.force_login(admin)

    read = client.get(POLICY_URL)
    write = client.patch(POLICY_URL, {"min_group_size": 1}, content_type="application/json")

    assert read.status_code == 200
    assert write.status_code == 403
    assert tenant_a.policy.min_group_size == 5


def test_an_owner_can_narrow_the_policy(client, tenant_a, owner):
    client.force_login(owner)

    response = client.patch(
        POLICY_URL,
        {"reporting_granularity": "individual", "min_group_size": 1},
        content_type="application/json",
    )

    assert response.status_code == 200
    tenant_a.policy.refresh_from_db()
    assert tenant_a.policy.reporting_granularity == "individual"
    assert tenant_a.policy.min_group_size == 1


def test_a_partial_update_leaves_other_fields_untouched(client, tenant_a, owner):
    """PATCH, not PUT -- a field left out of the request keeps its value."""
    tenant_a.policy.lawful_basis_note = "GDPR Art. 6(1)(f), legitimate interest"
    tenant_a.policy.save()

    client.force_login(owner)
    client.patch(POLICY_URL, {"min_group_size": 3}, content_type="application/json")

    tenant_a.policy.refresh_from_db()
    assert tenant_a.policy.min_group_size == 3
    assert tenant_a.policy.lawful_basis_note == "GDPR Art. 6(1)(f), legitimate interest"
    # And the granularity, never mentioned in the request, is also untouched.
    assert tenant_a.policy.reporting_granularity == DataPolicy.Granularity.TEAM_ONLY


def test_collect_line_attribution_is_writable_by_the_owner(client, tenant_a, owner):
    client.force_login(owner)

    response = client.patch(
        POLICY_URL, {"collect_line_attribution": True}, content_type="application/json"
    )

    assert response.status_code == 200
    tenant_a.policy.refresh_from_db()
    assert tenant_a.policy.collect_line_attribution is True


def test_min_group_size_below_one_is_rejected(client, tenant_a, owner):
    client.force_login(owner)

    response = client.patch(POLICY_URL, {"min_group_size": 0}, content_type="application/json")

    assert response.status_code == 400
    tenant_a.policy.refresh_from_db()
    assert tenant_a.policy.min_group_size == 5


def test_a_foreign_owner_gets_404_not_403(client, tenant_a, tenant_b, make_user, make_member):
    """The isolation sweep already covers this route; asserted directly too,
    since a PATCH-capable endpoint is exactly the kind of route a copy-pasted
    permission check gets subtly wrong."""
    outsider = make_user("owner@globex.example")
    make_member(outsider, tenant_b, Role.OWNER)
    client.force_login(outsider)

    response = client.get(POLICY_URL)

    assert response.status_code == 404


def test_an_unauthenticated_caller_cannot_read_or_write(client, tenant_a):
    assert client.get(POLICY_URL).status_code in (401, 403, 404)
    assert client.patch(
        POLICY_URL, {"min_group_size": 1}, content_type="application/json"
    ).status_code in (401, 403, 404)


# --- the repository filter, which is the one field with a direction --------
#
# Every other field here is owner-only in both directions. Turning collection
# *off* is the urgent direction: an admin who finds the pipeline recording
# their colleagues' side projects should be able to stop it now, not when
# whoever holds the owner seat is back from leave. Turning it on widens what
# the product records about people, which is what the owner gate is for.


def test_an_admin_can_stop_collecting_repositories_outside_the_organisation(
    client, tenant_a, admin
):
    tenant_a.policy.collect_local_repos = True
    tenant_a.policy.save(update_fields=["collect_local_repos"])
    client.force_login(admin)

    response = client.patch(
        POLICY_URL, data={"collect_local_repos": False}, content_type="application/json"
    )

    assert response.status_code == 200
    tenant_a.policy.refresh_from_db()
    assert tenant_a.policy.collect_local_repos is False


def test_an_admin_cannot_start_collecting_them(client, tenant_a, admin):
    client.force_login(admin)

    response = client.patch(
        POLICY_URL, data={"collect_local_repos": True}, content_type="application/json"
    )

    assert response.status_code == 403
    tenant_a.policy.refresh_from_db()
    assert tenant_a.policy.collect_local_repos is False


def test_an_admin_cannot_smuggle_another_field_in_alongside(client, tenant_a, admin):
    """A narrowing PATCH is narrowing in whole, or it is not one."""
    client.force_login(admin)

    response = client.patch(
        POLICY_URL,
        data={"collect_local_repos": False, "min_group_size": 1},
        content_type="application/json",
    )

    assert response.status_code == 403
    tenant_a.policy.refresh_from_db()
    assert tenant_a.policy.min_group_size == 5


def test_an_admin_cannot_widen_the_allow_list(client, tenant_a, admin):
    """Adding a pattern only ever includes more repositories, so it is the owner's."""
    client.force_login(admin)

    response = client.patch(
        POLICY_URL,
        data={"repo_allow": ["github.com/*"]},
        content_type="application/json",
    )

    assert response.status_code == 403


def test_the_owner_may_turn_it_back_on(client, tenant_a, owner):
    client.force_login(owner)

    response = client.patch(
        POLICY_URL, data={"collect_local_repos": True}, content_type="application/json"
    )

    assert response.status_code == 200
    assert response.json()["collect_local_repos"] is True


def test_a_member_still_cannot_touch_it(client, tenant_a, member):
    client.force_login(member)

    response = client.patch(
        POLICY_URL, data={"collect_local_repos": False}, content_type="application/json"
    )

    assert response.status_code == 403


def test_the_policy_says_whether_the_filter_can_do_anything_yet(client, tenant_a, member):
    """`collect_unknown_repos=False` is inert until we know one repository they own.

    An admin who switches it on, sees nothing change and is told nothing has
    no way to tell that from a filter that is simply not working.
    """
    client.force_login(member)

    body = client.get(POLICY_URL).json()

    assert body["repo_filter_enforcing"] is False
    assert body["repo_owners"] == []


def test_each_refusal_says_which_kind_it_is(client, tenant_a, admin, member):
    """A member needs a different role; an admin needs a narrower request.

    One message for both would send an admin looking for whoever holds the
    owner seat when the fix was to stop sending the extra field.
    """
    client.force_login(member)
    as_member = client.patch(
        POLICY_URL, data={"collect_local_repos": False}, content_type="application/json"
    ).json()["detail"]

    client.force_login(admin)
    as_admin = client.patch(
        POLICY_URL, data={"collect_local_repos": True}, content_type="application/json"
    ).json()["detail"]

    assert "owner or admin" in as_member
    assert "widen" in as_admin
    assert as_member != as_admin
