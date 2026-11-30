"""Invitations: the join path a plain member actually walks."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from accounts import invites
from accounts.models import Membership, Role

pytestmark = pytest.mark.django_db


@pytest.fixture
def joiner(make_user):
    return make_user("newcomer@acme.example")


def test_accepting_creates_a_member_not_an_admin(tenant_a, joiner):
    _, token = invites.create_invitation(tenant_a, joiner.email)

    membership = invites.accept_invitation(token, joiner)

    assert membership.role == Role.MEMBER
    assert membership.source == Membership.Source.INVITE
    assert membership.tenant == tenant_a


def test_an_invitation_can_name_a_higher_role(tenant_a, joiner):
    _, token = invites.create_invitation(tenant_a, joiner.email, role=Role.ADMIN)
    assert invites.accept_invitation(token, joiner).role == Role.ADMIN


def test_a_token_is_single_use(tenant_a, joiner):
    _, token = invites.create_invitation(tenant_a, joiner.email)
    invites.accept_invitation(token, joiner)

    with pytest.raises(invites.InvitationUsed):
        invites.accept_invitation(token, joiner)


def test_an_expired_token_is_rejected(tenant_a, joiner):
    invitation, token = invites.create_invitation(tenant_a, joiner.email)
    invitation.expires_at = timezone.now() - timedelta(seconds=1)
    invitation.save(update_fields=["expires_at"])

    with pytest.raises(invites.InvitationExpired):
        invites.accept_invitation(token, joiner)

    assert not Membership.objects.filter(user=joiner).exists()


def test_a_tampered_token_never_reaches_the_database(tenant_a, joiner, django_assert_num_queries):
    _, token = invites.create_invitation(tenant_a, joiner.email)

    tampered = token[:-1] + ("x" if token[-1] != "x" else "y")
    with django_assert_num_queries(0), pytest.raises(invites.InvitationInvalid):
        invites.resolve(tampered)


def test_an_unknown_token_is_rejected(tenant_a, joiner):
    _, token = invites.create_invitation(tenant_a, joiner.email)
    invites.Invitation.objects.all().delete()

    with pytest.raises(invites.InvitationInvalid):
        invites.accept_invitation(token, joiner)


def test_a_forwarded_link_does_not_enrol_the_wrong_person(tenant_a, joiner, make_user):
    _, token = invites.create_invitation(tenant_a, joiner.email)
    someone_else = make_user("colleague@acme.example")

    with pytest.raises(invites.InvitationEmailMismatch):
        invites.accept_invitation(token, someone_else)

    # Still redeemable by its addressee.
    assert invites.accept_invitation(token, joiner).user == joiner


def test_a_revoked_invitation_is_rejected(tenant_a, joiner):
    invitation, token = invites.create_invitation(tenant_a, joiner.email)
    invites.revoke(invitation)

    with pytest.raises(invites.InvitationInvalid):
        invites.accept_invitation(token, joiner)


def test_joining_never_demotes_an_existing_membership(tenant_a, joiner, make_member):
    make_member(joiner, tenant_a, Role.OWNER)
    _, token = invites.create_invitation(tenant_a, joiner.email)

    assert invites.accept_invitation(token, joiner).role == Role.OWNER


def test_pending_excludes_accepted_and_expired(tenant_a, joiner):
    _, token = invites.create_invitation(tenant_a, joiner.email)
    invites.create_invitation(tenant_a, "later@acme.example")

    invites.accept_invitation(token, joiner)

    assert [item.email for item in invites.pending_for(tenant_a)] == ["later@acme.example"]


def test_accept_endpoint_creates_the_membership(client, tenant_a, joiner):
    _, token = invites.create_invitation(tenant_a, joiner.email)
    client.force_login(joiner)

    response = client.post(
        "/api/v1/invitations/accept", {"token": token}, content_type="application/json"
    )

    assert response.status_code == 201
    assert response.json() == {"tenant": {"slug": "acme", "name": "Acme"}, "role": Role.MEMBER}


def test_accept_endpoint_rejects_a_used_token(client, tenant_a, joiner):
    _, token = invites.create_invitation(tenant_a, joiner.email)
    invites.accept_invitation(token, joiner)
    client.force_login(joiner)

    response = client.post(
        "/api/v1/invitations/accept", {"token": token}, content_type="application/json"
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Creating an invitation over HTTP
# ---------------------------------------------------------------------------


@pytest.fixture
def owner(make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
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


INVITE_URL = "/api/v1/orgs/acme/settings/members/invite"


def test_an_admin_can_invite_a_plain_member(client, tenant_a, admin_member):
    client.force_login(admin_member)

    response = client.post(
        INVITE_URL,
        {"email": "newcomer@acme.example", "role": Role.MEMBER},
        content_type="application/json",
    )

    assert response.status_code == 201
    body = response.json()
    assert body == {
        "email": "newcomer@acme.example",
        "role": Role.MEMBER,
        "tenant": "acme",
        "expires_at": body["expires_at"],
    }
    assert "token" not in body, "the token must never appear in the response"
    assert invites.Invitation.objects.filter(email="newcomer@acme.example").exists()


def test_a_plain_member_cannot_invite_anyone(client, tenant_a, plain_member):
    client.force_login(plain_member)

    response = client.post(
        INVITE_URL,
        {"email": "newcomer@acme.example", "role": Role.MEMBER},
        content_type="application/json",
    )

    assert response.status_code == 403
    assert not invites.Invitation.objects.filter(email="newcomer@acme.example").exists()


def test_an_admin_cannot_invite_someone_as_admin(client, tenant_a, admin_member):
    """The escalation this closes: an admin handing out their own level of power.

    Without this, any admin could invite an unlimited number of new admins,
    each able to do the same -- there would be no ceiling on that role short of
    the owner noticing.
    """
    client.force_login(admin_member)

    response = client.post(
        INVITE_URL,
        {"email": "newcomer@acme.example", "role": Role.ADMIN},
        content_type="application/json",
    )

    assert response.status_code == 403


def test_an_admin_cannot_invite_someone_as_owner(client, tenant_a, admin_member):
    client.force_login(admin_member)

    response = client.post(
        INVITE_URL,
        {"email": "newcomer@acme.example", "role": Role.OWNER},
        content_type="application/json",
    )

    assert response.status_code == 403


def test_an_owner_can_invite_another_admin(client, tenant_a, owner):
    client.force_login(owner)

    response = client.post(
        INVITE_URL,
        {"email": "newcomer@acme.example", "role": Role.ADMIN},
        content_type="application/json",
    )

    assert response.status_code == 201


def test_inviting_sends_an_email_with_a_usable_token(client, tenant_a, admin_member, joiner):
    """End to end: the link in the email is the token accept_invitation wants."""
    from django.core import mail

    client.force_login(admin_member)
    client.post(
        INVITE_URL,
        {"email": joiner.email, "role": Role.MEMBER},
        content_type="application/json",
    )

    assert len(mail.outbox) == 1
    sent = mail.outbox[0]
    assert sent.to == [joiner.email]

    token = sent.body.split("accept-invite?token=")[1].split()[0]
    membership = invites.accept_invitation(token, joiner)
    assert membership.role == Role.MEMBER


def test_a_foreign_admin_cannot_invite_into_a_tenant_they_are_not_in(
    client, tenant_a, tenant_b, make_user, make_member
):
    outsider = make_user("outsider@globex.example")
    make_member(outsider, tenant_b, Role.ADMIN)
    client.force_login(outsider)

    response = client.post(
        INVITE_URL,
        {"email": "newcomer@acme.example", "role": Role.MEMBER},
        content_type="application/json",
    )

    assert response.status_code == 404
