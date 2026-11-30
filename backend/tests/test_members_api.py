"""Members, role changes, removal and invitation management over HTTP.

Modelled on `test_onboarding_invites.py`'s HTTP section: `client.force_login`,
one tenant (`tenant_a`), and fixtures for each role rather than re-deriving a
membership inline in every test.
"""

from __future__ import annotations

import pytest

from accounts import invites
from accounts.models import Membership, Role
from tenants.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    return user


@pytest.fixture
def second_owner(make_user, make_member, tenant_a):
    user = make_user("owner2@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    return user


@pytest.fixture
def admin_member(make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    return user


@pytest.fixture
def plain_member(make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    return user


@pytest.fixture
def team(tenant_a):
    return Team.objects.create(tenant=tenant_a, external_id="platform", name="Platform")


def membership_id(user, tenant) -> int:
    return Membership.objects.get(user=user, tenant=tenant).pk


MEMBERS_URL = "/api/v1/orgs/acme/settings/members"


def member_url(user, tenant) -> str:
    return f"{MEMBERS_URL}/{membership_id(user, tenant)}"


def test_any_member_lists_teams_for_the_assignment_picker(client, tenant_a, plain_member, team):
    client.force_login(plain_member)

    response = client.get("/api/v1/orgs/acme/settings/teams")

    assert response.status_code == 200
    assert response.json() == {"teams": [{"id": team.pk, "name": "Platform"}]}


# ---------------------------------------------------------------------------
# 1. A plain member can list, but not mutate.
# ---------------------------------------------------------------------------


def test_a_member_can_list_members(client, tenant_a, plain_member, owner):
    client.force_login(plain_member)

    response = client.get(MEMBERS_URL)

    assert response.status_code == 200
    emails = {row["user"]["email"] for row in response.json()["members"]}
    assert emails == {"member@acme.example", "owner@acme.example"}


def test_a_member_cannot_patch_or_delete_a_member(client, tenant_a, plain_member, admin_member):
    client.force_login(plain_member)
    url = member_url(admin_member, tenant_a)

    patch = client.patch(url, {"role": Role.MEMBER}, content_type="application/json")
    assert patch.status_code == 403
    assert client.delete(url).status_code == 403


# ---------------------------------------------------------------------------
# 2. An admin: may touch member/team_lead rows, never admin/owner ones.
# ---------------------------------------------------------------------------


def test_an_admin_promotes_a_member_to_team_lead_with_a_team(
    client, tenant_a, admin_member, plain_member, team
):
    client.force_login(admin_member)

    response = client.patch(
        member_url(plain_member, tenant_a),
        {"role": Role.TEAM_LEAD, "team": team.pk},
        content_type="application/json",
    )

    assert response.status_code == 200
    body = response.json()
    assert body["role"] == Role.TEAM_LEAD
    assert body["team"] == {"id": team.pk, "name": "Platform"}


def test_an_admin_cannot_promote_a_member_to_admin(client, tenant_a, admin_member, plain_member):
    client.force_login(admin_member)

    response = client.patch(
        member_url(plain_member, tenant_a),
        {"role": Role.ADMIN},
        content_type="application/json",
    )

    assert response.status_code == 403


def test_an_admin_cannot_demote_an_owner(client, tenant_a, admin_member, owner):
    client.force_login(admin_member)

    response = client.patch(
        member_url(owner, tenant_a),
        {"role": Role.MEMBER},
        content_type="application/json",
    )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 3. An owner: may touch anyone but self, and never past the last owner.
# ---------------------------------------------------------------------------


def test_an_owner_promotes_a_member_to_admin(client, tenant_a, owner, plain_member):
    client.force_login(owner)

    response = client.patch(
        member_url(plain_member, tenant_a),
        {"role": Role.ADMIN},
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["role"] == Role.ADMIN


def test_an_owner_demotes_the_only_other_owner(client, tenant_a, owner, second_owner):
    client.force_login(owner)

    response = client.patch(
        member_url(second_owner, tenant_a),
        {"role": Role.ADMIN},
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["role"] == Role.ADMIN


def test_an_owner_cannot_demote_self(client, tenant_a, owner, second_owner):
    """Deliberately a 2-owner tenant: demoting self here would still leave an
    owner behind, so a 400 here is the self-service rule, not the last-owner
    count -- isolating which invariant actually fired."""
    client.force_login(owner)

    response = client.patch(
        member_url(owner, tenant_a),
        {"role": Role.ADMIN},
        content_type="application/json",
    )

    assert response.status_code == 400
    assert Membership.objects.get(user=owner, tenant=tenant_a).role == Role.OWNER


def test_demoting_the_last_owner_is_refused(client, tenant_a, owner):
    """A solo-owner tenant: self and last-owner coincide here by construction
    -- the permission model requires the actor to already be an owner to
    touch an owner row at all, so the only owner and the only eligible actor
    are the same person. Both invariants fire; either message is a 400."""
    client.force_login(owner)

    response = client.patch(
        member_url(owner, tenant_a),
        {"role": Role.ADMIN},
        content_type="application/json",
    )

    assert response.status_code == 400
    assert Membership.objects.get(user=owner, tenant=tenant_a).role == Role.OWNER


# ---------------------------------------------------------------------------
# 4. Removal mirrors the role-change invariants.
# ---------------------------------------------------------------------------


def test_an_admin_removes_a_member(client, tenant_a, admin_member, plain_member):
    client.force_login(admin_member)

    response = client.delete(member_url(plain_member, tenant_a))

    assert response.status_code == 204
    assert not Membership.objects.filter(user=plain_member, tenant=tenant_a).exists()


def test_removing_the_last_owner_is_refused(client, tenant_a, owner):
    client.force_login(owner)

    response = client.delete(member_url(owner, tenant_a))

    assert response.status_code == 400
    assert Membership.objects.filter(user=owner, tenant=tenant_a).exists()


def test_removing_self_is_refused_even_with_another_owner_present(
    client, tenant_a, owner, second_owner
):
    client.force_login(owner)

    response = client.delete(member_url(owner, tenant_a))

    assert response.status_code == 400
    assert Membership.objects.filter(user=owner, tenant=tenant_a).exists()


# ---------------------------------------------------------------------------
# 5. Invitations: list, revoke, and a revoked token stops working.
# ---------------------------------------------------------------------------


INVITATIONS_URL = f"{MEMBERS_URL}/invitations"


def test_an_admin_lists_pending_invitations(client, tenant_a, admin_member):
    invites.create_invitation(tenant_a, "pending@acme.example")
    client.force_login(admin_member)

    response = client.get(INVITATIONS_URL)

    assert response.status_code == 200
    body = response.json()["invitations"]
    assert [row["email"] for row in body] == ["pending@acme.example"]
    assert "token" not in body[0]


def test_a_member_cannot_list_invitations(client, tenant_a, plain_member):
    client.force_login(plain_member)

    assert client.get(INVITATIONS_URL).status_code == 403


def test_revoking_an_invitation_then_accepting_it_fails(client, tenant_a, admin_member, make_user):
    invitation, token = invites.create_invitation(tenant_a, "pending@acme.example")
    client.force_login(admin_member)

    response = client.delete(f"{INVITATIONS_URL}/{invitation.pk}")
    assert response.status_code == 204

    joiner = make_user("pending@acme.example")
    with pytest.raises(invites.InvitationInvalid):
        invites.accept_invitation(token, joiner)


def test_revoking_an_already_revoked_invitation_404s(client, tenant_a, admin_member):
    invitation, _ = invites.create_invitation(tenant_a, "pending@acme.example")
    invites.revoke(invitation)
    client.force_login(admin_member)

    assert client.delete(f"{INVITATIONS_URL}/{invitation.pk}").status_code == 404


# ---------------------------------------------------------------------------
# 6. A foreign tenant gets 404 on every mutating route, never 403.
# ---------------------------------------------------------------------------


def test_foreign_tenant_gets_404_on_every_mutating_route(
    client, tenant_a, tenant_b, user_b, plain_member
):
    client.force_login(user_b)
    target = membership_id(plain_member, tenant_a)
    invitation, _ = invites.create_invitation(tenant_a, "pending@acme.example")

    routes = [
        lambda: client.patch(
            f"{MEMBERS_URL}/{target}", {"role": Role.ADMIN}, content_type="application/json"
        ),
        lambda: client.delete(f"{MEMBERS_URL}/{target}"),
        lambda: client.get(INVITATIONS_URL),
        lambda: client.delete(f"{INVITATIONS_URL}/{invitation.pk}"),
    ]
    for call in routes:
        assert call().status_code == 404
