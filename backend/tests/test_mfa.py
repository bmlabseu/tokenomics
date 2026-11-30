"""TOTP enrolment, and the login gate it imposes.

`allauth.mfa.totp.internal.auth.validate_totp_code` accepts
`app_settings.TOTP_INSECURE_BYPASS_CODE` for exactly this: a fixed code a
test can present without generating a real HOTP value, gated to DEBUG-only
by allauth itself (see its own `ImproperlyConfigured` guard) so it can never
leak into a real deployment.
"""

from __future__ import annotations

import pytest
from allauth.mfa.models import Authenticator

from accounts import mfa
from audit.models import AuditEvent

pytestmark = pytest.mark.django_db

BYPASS_CODE = "000000"

LOGIN = "/api/v1/auth/login"
MFA_VERIFY = "/api/v1/auth/mfa/verify"
MFA_STATUS = "/api/v1/auth/mfa"
TOTP_ACTIVATE = "/api/v1/auth/mfa/totp/activate"
TOTP_DEACTIVATE = "/api/v1/auth/mfa/totp/deactivate"


@pytest.fixture(autouse=True)
def bypass_code(settings):
    settings.DEBUG = True
    settings.MFA_TOTP_INSECURE_BYPASS_CODE = BYPASS_CODE


@pytest.fixture
def user(make_user, make_member, tenant_a):
    # Membership matters here, not just the User row: security_audit.record_for_user
    # resolves the caller's tenant from their memberships (see its own
    # docstring), so a user with none produces no audit row -- exercised
    # separately, this fixture is for the tests that assert one does land.
    person = make_user("ada@acme.example", password="correct-horse-battery-staple")
    make_member(person, tenant_a)
    return person


def test_a_user_with_no_totp_is_not_gated_at_login(client, user):
    response = client.post(
        LOGIN,
        {"email": user.email, "password": "correct-horse-battery-staple"},
        content_type="application/json",
    )
    assert response.status_code == 200
    assert "mfa_required" not in response.json()


def test_enrolling_totp_requires_a_valid_code(client, user):
    client.force_login(user)

    provisioning = client.post(TOTP_ACTIVATE, {}, content_type="application/json").json()
    assert provisioning["enabled"] is False
    assert provisioning["secret"]
    assert provisioning["otpauth_url"].startswith("otpauth://totp/")

    rejected = client.post(TOTP_ACTIVATE, {"code": "999999"}, content_type="application/json")
    # The bypass code above is deliberately the only code the test env
    # accepts, so "any other code" and "an actually wrong code" are the same
    # assertion; a real code needs a real TOTP computation this suite does
    # not need in order to prove the gate rejects a bad one.
    assert rejected.status_code == 400
    assert not mfa.is_enabled(user)

    confirmed = client.post(TOTP_ACTIVATE, {"code": BYPASS_CODE}, content_type="application/json")
    assert confirmed.status_code == 200
    assert confirmed.json()["enabled"] is True
    assert mfa.is_enabled(user)
    assert AuditEvent.objects.filter(action="mfa.totp_enabled").exists()


def test_cannot_re_enroll_while_already_enrolled(client, user):
    client.force_login(user)
    client.post(TOTP_ACTIVATE, {}, content_type="application/json")
    client.post(TOTP_ACTIVATE, {"code": BYPASS_CODE}, content_type="application/json")

    response = client.post(TOTP_ACTIVATE, {}, content_type="application/json")
    assert response.status_code == 400


def test_a_login_with_totp_enabled_is_gated_until_a_code_is_verified(client, user):
    client.force_login(user)
    client.post(TOTP_ACTIVATE, {}, content_type="application/json")
    client.post(TOTP_ACTIVATE, {"code": BYPASS_CODE}, content_type="application/json")
    client.logout()

    login_response = client.post(
        LOGIN,
        {"email": user.email, "password": "correct-horse-battery-staple"},
        content_type="application/json",
    )
    assert login_response.status_code == 200
    assert login_response.json() == {"mfa_required": True}

    # Not signed in yet -- MfaStatusView requires authentication, and the
    # pending login has not called django.contrib.auth.login().
    assert client.get(MFA_STATUS).status_code in (401, 403)

    verify_response = client.post(
        MFA_VERIFY, {"code": BYPASS_CODE}, content_type="application/json"
    )
    assert verify_response.status_code == 200
    assert verify_response.json()["email"] == user.email

    assert client.get(MFA_STATUS).json() == {"totp_enabled": True}


def test_a_wrong_code_does_not_complete_the_login(client, user):
    client.force_login(user)
    client.post(TOTP_ACTIVATE, {}, content_type="application/json")
    client.post(TOTP_ACTIVATE, {"code": BYPASS_CODE}, content_type="application/json")
    client.logout()

    client.post(
        LOGIN,
        {"email": user.email, "password": "correct-horse-battery-staple"},
        content_type="application/json",
    )
    rejected = client.post(MFA_VERIFY, {"code": "111111"}, content_type="application/json")
    assert rejected.status_code == 400
    assert client.get(MFA_STATUS).status_code in (401, 403)


def test_verifying_with_no_pending_login_is_refused(client, user):
    response = client.post(MFA_VERIFY, {"code": BYPASS_CODE}, content_type="application/json")
    assert response.status_code == 400


def test_deactivating_totp_removes_the_authenticator_and_lifts_the_gate(client, user):
    client.force_login(user)
    client.post(TOTP_ACTIVATE, {}, content_type="application/json")
    client.post(TOTP_ACTIVATE, {"code": BYPASS_CODE}, content_type="application/json")

    response = client.post(TOTP_DEACTIVATE, {}, content_type="application/json")
    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert not Authenticator.objects.filter(user=user).exists()
    assert AuditEvent.objects.filter(action="mfa.totp_disabled").exists()

    client.logout()
    login_response = client.post(
        LOGIN,
        {"email": user.email, "password": "correct-horse-battery-staple"},
        content_type="application/json",
    )
    assert "mfa_required" not in login_response.json()
