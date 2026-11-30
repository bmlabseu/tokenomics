"""Identifier-first login.

The SPA posts an email to /auth/realm, then password or an IdP redirect. Until
these routed, the login page degraded to a password form that posted to a 404 --
the product was unusable from a browser.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.django_db

REALM = "/api/v1/auth/realm"
LOGIN = "/api/v1/auth/login"
LOGOUT = "/api/v1/auth/logout"


@pytest.fixture
def user(make_user):
    return make_user("dev@acme.example", password="correct-horse-battery")


def test_realm_of_an_unclaimed_domain_is_password(client):
    body = client.post(REALM, {"email": "someone@nowhere.example"}, "application/json").json()

    assert body["method"] == "password"
    assert body["tenant"] is None


def test_realm_seeds_the_csrf_cookie(client):
    """The SPA reads csrftoken to echo it on the login POST."""
    response = client.post(REALM, {"email": "a@b.example"}, "application/json")

    assert "csrftoken" in response.cookies


def test_realm_does_not_reveal_whether_the_account_exists(client, user):
    """Otherwise the login page is a membership oracle for any organisation."""
    known = client.post(REALM, {"email": user.email}, "application/json").json()
    unknown = client.post(REALM, {"email": "ghost@acme.example"}, "application/json").json()

    assert known == unknown


def test_realm_rejects_a_malformed_address(client):
    assert client.post(REALM, {"email": "not-an-email"}, "application/json").status_code == 400


def test_login_succeeds_and_creates_a_session(client, user):
    response = client.post(
        LOGIN, {"email": user.email, "password": "correct-horse-battery"}, "application/json"
    )

    assert response.status_code == 200
    assert response.json()["email"] == user.email
    assert client.session.get("_auth_user_id") == str(user.pk)


def test_login_with_a_wrong_password_fails(client, user):
    response = client.post(LOGIN, {"email": user.email, "password": "wrong"}, "application/json")

    assert response.status_code == 400
    assert "_auth_user_id" not in client.session


def test_an_unknown_address_is_indistinguishable_from_a_wrong_password(client, user):
    wrong = client.post(LOGIN, {"email": user.email, "password": "wrong"}, "application/json")
    missing = client.post(
        LOGIN, {"email": "ghost@acme.example", "password": "wrong"}, "application/json"
    )

    assert wrong.status_code == missing.status_code
    assert wrong.json()["detail"] == missing.json()["detail"]


def test_login_is_refused_when_the_tenant_requires_sso(client, user, monkeypatch):
    """The control an enterprise security review asks for by name.

    A user who still has a password must not be able to bypass their
    organisation's IdP with it.
    """
    monkeypatch.setattr(
        "accounts.auth_registry.resolve_realm",
        lambda email: {
            "method": "sso",
            "tenant": "acme",
            "provider": "saml",
            "start_url": "/api/v1/x/sso/acme/start",
            "password_allowed": False,
        },
    )

    response = client.post(
        LOGIN, {"email": user.email, "password": "correct-horse-battery"}, "application/json"
    )

    assert response.status_code == 403
    assert "_auth_user_id" not in client.session, "SSO enforcement was bypassed by a password"


def test_password_still_works_when_sso_is_optional(client, user, monkeypatch):
    monkeypatch.setattr(
        "accounts.auth_registry.resolve_realm",
        lambda email: {"method": "sso", "tenant": "acme", "password_allowed": True},
    )

    response = client.post(
        LOGIN, {"email": user.email, "password": "correct-horse-battery"}, "application/json"
    )

    assert response.status_code == 200


def test_logout_clears_the_session(client, user):
    client.post(
        LOGIN, {"email": user.email, "password": "correct-horse-battery"}, "application/json"
    )
    assert "_auth_user_id" in client.session

    assert client.post(LOGOUT).status_code == 204
    assert "_auth_user_id" not in client.session


def test_me_is_reachable_once_logged_in(client, user):
    """The SPA's single bootstrap call. A 403 here white-screens the app."""
    client.post(
        LOGIN, {"email": user.email, "password": "correct-horse-battery"}, "application/json"
    )

    assert client.get("/api/v1/me").status_code == 200


def test_allauths_password_login_view_is_not_reachable(client):
    """allauth is mounted for social login only; its own login form would skip
    resolve_realm()'s SSO check entirely."""
    assert client.get("/accounts/login/").status_code == 404


def test_social_signup_prerequisites_are_configured():
    """Two crashes the SAML overlay work surfaced, pinned so they stay fixed.

    allauth defaults ACCOUNT_USER_MODEL_USERNAME_FIELD to "username", which
    core's User does not have -- the first completed social login then dies in
    perform_login. And INSTALLED_APPS carries allauth.mfa, whose login stage
    imports fido2; without the [mfa] extra that import is the crash instead.
    """
    import importlib

    from django.conf import settings

    assert settings.ACCOUNT_USER_MODEL_USERNAME_FIELD is None
    assert importlib.import_module("fido2")
