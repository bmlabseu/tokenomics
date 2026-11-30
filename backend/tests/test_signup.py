"""Self-serve signup: create an account and its first organisation, together.

The two-question shape (`solo` vs `organisation`) exists because the two
postures genuinely disagree -- see test_tenant_bootstrap.py for what each
writes into DataPolicy. This file is about the HTTP surface: what a stranger
can create, what they cannot, and that a verification email actually goes out.
"""

from __future__ import annotations

import pytest
from django.core import mail
from django.db import IntegrityError

from accounts import verification
from accounts.models import Membership, Role, User
from tenants import provisioning
from tenants.models import DataPolicy, Tenant

pytestmark = pytest.mark.django_db

SIGNUP_URL = "/api/v1/auth/signup"


def signup(client, **overrides):
    payload = {
        "email": "founder@startup.example",
        "password": "correct-horse-battery-staple",
        "shape": "solo",
    }
    payload.update(overrides)
    return client.post(SIGNUP_URL, payload, content_type="application/json")


def test_a_solo_signup_creates_one_owner_of_one_tenant(client):
    response = signup(client)

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "founder@startup.example"

    user = User.objects.get(email="founder@startup.example")
    membership = Membership.objects.get(user=user)
    assert membership.role == Role.OWNER
    assert membership.source == Membership.Source.SIGNUP
    assert membership.tenant.shape == Tenant.Shape.SOLO
    assert membership.tenant.policy.reporting_granularity == DataPolicy.Granularity.INDIVIDUAL


def test_an_organisation_signup_requires_a_name(client):
    response = signup(client, shape="organisation")

    assert response.status_code == 400
    assert "organisation_name" in response.json()


def test_an_organisation_signup_uses_the_given_name(client):
    response = signup(client, shape="organisation", organisation_name="Acme, Inc")

    assert response.status_code == 201
    tenant = Membership.objects.get(user__email="founder@startup.example").tenant
    assert tenant.name == "Acme, Inc"
    assert tenant.shape == Tenant.Shape.ORGANISATION
    assert tenant.policy.reporting_granularity == DataPolicy.Granularity.TEAM_ONLY


def test_signup_logs_the_new_user_in(client):
    signup(client)

    me = client.get("/api/v1/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "founder@startup.example"


def test_an_existing_email_is_refused_not_silently_attached(client, make_user):
    """The security-relevant case.

    provisioning.provision() attaches a new tenant to an existing user without
    checking a password -- that is correct for an operator running
    provision_tenant, who already trusts the email they typed, and wrong for a
    stranger on the internet. Refusing at 409 is what stops anyone who merely
    knows a target's email from bootstrapping owner access onto their account.
    """
    make_user("founder@startup.example")

    response = signup(client)

    assert response.status_code == 409
    assert Membership.objects.filter(user__email="founder@startup.example").count() == 0


# ---------------------------------------------------------------------------
# The TOCTOU window between SignupView's pre-check and provision()
#
# The view's `User.objects.filter(...).exists()` check and the create it
# guards are not atomic with each other -- two concurrent signups for the
# same address can both pass the check before either commits. provision()
# repeats the check inside its own atomic block for exactly this reason;
# these tests exercise that inner check directly, since reproducing a real
# thread race against the test database is not what makes the fix correct --
# the check being inside the transaction is.
# ---------------------------------------------------------------------------


def test_provision_refuses_a_second_signup_for_the_same_email(make_user):
    make_user("founder@startup.example")

    with pytest.raises(provisioning.EmailAlreadyRegistered):
        provisioning.provision(
            slug="startup-2",
            name="Startup Two",
            shape=Tenant.Shape.SOLO,
            owner_email="founder@startup.example",
            owner_password="correct-horse-battery-staple",
            membership_source=Membership.Source.SIGNUP,
        )

    assert Tenant.objects.filter(slug="startup-2").exists() is False
    assert Membership.objects.filter(user__email="founder@startup.example").count() == 0


class _MissedTheRow:
    """A queryset stand-in for a SELECT that ran before the real row committed."""

    def first(self):
        return None


def test_provision_closes_the_residual_race_on_a_db_level_collision(monkeypatch):
    """The narrower race: two SELECTs both miss, so both requests reach
    create_user(). The DB's unique constraint on email is what actually
    decides the winner; provision() must turn the loser's IntegrityError into
    the same refusal rather than letting it surface as a 500.

    The winner's row is created for real, before provision() is even called,
    so it survives the loser's savepoint rollback exactly as a row committed
    on someone else's connection would. `filter()` is mocked to miss it
    anyway -- that is the whole premise of this race: the loser's own SELECT
    ran before the winner's commit was visible to it.
    """
    User.objects.create_user(email="racer@startup.example", password="someone-else-set-this")
    monkeypatch.setattr(User.objects, "filter", lambda **kwargs: _MissedTheRow())

    def create_user_raises(*, email, password):
        raise IntegrityError("duplicate key value violates unique constraint")

    monkeypatch.setattr(User.objects, "create_user", create_user_raises)

    with pytest.raises(provisioning.EmailAlreadyRegistered):
        provisioning.provision(
            slug="race",
            name="Race",
            shape=Tenant.Shape.SOLO,
            owner_email="racer@startup.example",
            owner_password="correct-horse-battery-staple",
            membership_source=Membership.Source.SIGNUP,
        )

    assert Membership.objects.filter(user__email="racer@startup.example").count() == 0


def test_manual_attach_still_recovers_from_the_same_db_level_collision(monkeypatch):
    """The CLI's --attach path takes the other branch on the same race: it
    re-reads and attaches rather than refusing, because the caller already
    trusts the email belongs to the person they mean to add a tenant for.
    """
    User.objects.create_user(email="cto@acme.example", password="someone-else-set-this")
    monkeypatch.setattr(User.objects, "filter", lambda **kwargs: _MissedTheRow())

    def create_user_raises(*, email, password):
        raise IntegrityError("duplicate key value violates unique constraint")

    monkeypatch.setattr(User.objects, "create_user", create_user_raises)

    provisioned = provisioning.provision(
        slug="acme-manual",
        name="Acme Manual",
        shape=Tenant.Shape.ORGANISATION,
        owner_email="cto@acme.example",
        owner_password=None,
        membership_source=Membership.Source.MANUAL,
    )

    assert provisioned.user_created is False
    assert provisioned.user.email == "cto@acme.example"
    assert provisioned.membership.source == Membership.Source.MANUAL


def test_two_signups_with_similar_names_get_distinct_slugs(client):
    signup(client, shape="organisation", organisation_name="Acme")
    signup(
        client,
        email="second@other.example",
        shape="organisation",
        organisation_name="Acme",
    )

    slugs = set(Tenant.objects.filter(name="Acme").values_list("slug", flat=True))
    assert len(slugs) == 2


def test_signup_sends_a_verification_email(client):
    signup(client)

    assert len(mail.outbox) == 1
    sent = mail.outbox[0]
    assert sent.to == ["founder@startup.example"]
    assert "verify-email?token=" in sent.body


def test_a_password_shorter_than_the_floor_is_rejected(client):
    response = signup(client, password="short")
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Password strength -- delegated to AUTH_PASSWORD_VALIDATORS
#
# The serializer used to enforce its own min_length=10, a second, weaker
# floor that could diverge from the real settings-driven policy (min_length
# 12, plus similarity/common-password/numeric checks) without either side
# noticing. These prove the real validators are wired in, not just a length
# check with the same name.
# ---------------------------------------------------------------------------


def test_a_password_between_the_old_floor_and_the_real_one_is_still_rejected(client):
    """11 characters cleared the old min_length=10 but not the real min_length=12."""
    response = signup(client, password="eleven-char")
    assert response.status_code == 400
    assert "password" in response.json()


def test_a_common_password_is_rejected_even_if_long_enough(client):
    response = signup(client, password="password1234")
    assert response.status_code == 400
    assert "password" in response.json()


def test_an_all_numeric_password_is_rejected(client):
    response = signup(client, password="123456789012")
    assert response.status_code == 400
    assert "password" in response.json()


def test_a_password_too_similar_to_the_email_is_rejected(client):
    response = signup(client, email="founder@startup.example", password="founderstartup")
    assert response.status_code == 400
    assert "password" in response.json()


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

VERIFY_URL = "/api/v1/auth/verify-email"


def test_a_valid_token_verifies_the_address(client, make_user):
    user = make_user("dev@acme.example")
    token = verification.issue_token(user)

    response = client.post(VERIFY_URL, {"token": token}, content_type="application/json")

    assert response.status_code == 200
    assert response.json() == {"email": "dev@acme.example", "verified": True}
    user.refresh_from_db()
    assert user.email_verified_at is not None


def test_verifying_twice_is_harmless(client, make_user):
    user = make_user("dev@acme.example")
    token = verification.issue_token(user)
    client.post(VERIFY_URL, {"token": token}, content_type="application/json")
    first_stamp = User.objects.get(pk=user.pk).email_verified_at

    response = client.post(VERIFY_URL, {"token": token}, content_type="application/json")

    assert response.status_code == 200
    assert User.objects.get(pk=user.pk).email_verified_at == first_stamp


def test_a_tampered_token_is_refused(client):
    response = client.post(
        VERIFY_URL, {"token": "not-a-real-token"}, content_type="application/json"
    )
    assert response.status_code == 400


def test_an_expired_token_is_refused(client, make_user, monkeypatch):
    import time as time_module

    user = make_user("dev@acme.example")
    token = verification.issue_token(user)

    # TimestampSigner reads the stdlib clock directly (django.core.signing
    # imports `time` at module level), so that is the one clock to move --
    # patching django.utils.timezone.now would leave this signer's notion of
    # "now" untouched while quietly perturbing every auto_now field for the
    # rest of the test.
    real_time = time_module.time
    monkeypatch.setattr(
        "django.core.signing.time.time", lambda: real_time() + verification.TTL.total_seconds() + 60
    )

    response = client.post(VERIFY_URL, {"token": token}, content_type="application/json")

    assert response.status_code == 400
