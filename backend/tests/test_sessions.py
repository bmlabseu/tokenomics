"""Session tracking, revocation, password-change fan-out, and the idle/
absolute expiry middleware."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from django.contrib.sessions.models import Session
from django.utils import timezone

from accounts import sessions as accounts_sessions
from accounts.middleware import SessionIdleTimeoutMiddleware
from accounts.models import UserSession
from audit.models import AuditEvent

pytestmark = pytest.mark.django_db

SESSIONS = "/api/v1/auth/sessions"
CHANGE_PASSWORD = "/api/v1/auth/password/change"
LOGIN = "/api/v1/auth/login"


@pytest.fixture
def user(make_user, make_member, tenant_a):
    person = make_user("ada@acme.example", password="correct-horse-battery-staple")
    make_member(person, tenant_a)
    return person


def test_logging_in_records_a_trackable_session(client, user):
    client.post(
        LOGIN,
        {"email": user.email, "password": "correct-horse-battery-staple"},
        content_type="application/json",
    )
    assert UserSession.objects.filter(user=user).count() == 1


def test_a_user_sees_their_own_sessions_and_which_one_is_current(client, user):
    client.force_login(user)
    # force_login does not run through LoginView (and so never calls
    # accounts.sessions.track), so track the session by hand here to
    # exercise the listing honestly.
    session = client.session
    UserSession.objects.create(user=user, session_key=session.session_key)

    response = client.get(SESSIONS)
    rows = response.json()["sessions"]
    assert len(rows) == 1
    assert rows[0]["current"] is True


def test_revoking_a_session_deletes_the_underlying_django_session(client, user):
    client.force_login(user)
    session_key = client.session.session_key
    row = UserSession.objects.create(user=user, session_key=session_key)

    response = client.delete(f"{SESSIONS}/{row.pk}")
    assert response.status_code == 204
    assert not UserSession.objects.filter(pk=row.pk).exists()
    assert not Session.objects.filter(pk=session_key).exists()


def test_revocation_invalidates_the_session_immediately(client, user):
    """The point of revoke: the *next* request on that cookie is anonymous,
    not just absent from a list somewhere."""
    client.force_login(user)
    session_key = client.session.session_key
    row = UserSession.objects.create(user=user, session_key=session_key)

    assert client.get(SESSIONS).status_code == 200

    accounts_sessions.revoke(row)

    # Same client (same cookie jar) -- the session it points at is gone.
    response = client.get(SESSIONS)
    assert response.status_code in (401, 403)


def test_a_user_cannot_revoke_someone_elses_session(client, user, make_user):
    stranger = make_user("stranger@acme.example")
    stranger_key = "a" * 32
    Session.objects.create(
        session_key=stranger_key, session_data="", expire_date=timezone.now() + timedelta(days=1)
    )
    row = UserSession.objects.create(user=stranger, session_key=stranger_key)

    client.force_login(user)
    response = client.delete(f"{SESSIONS}/{row.pk}")
    assert response.status_code == 404
    assert UserSession.objects.filter(pk=row.pk).exists()


def test_revoking_is_audited(client, user):
    client.force_login(user)
    session_key = client.session.session_key
    row = UserSession.objects.create(user=user, session_key=session_key)

    client.delete(f"{SESSIONS}/{row.pk}")
    assert AuditEvent.objects.filter(action="user.session_revoked").exists()


# -- password change fans out to every other session -------------------------


def test_changing_the_password_revokes_other_sessions_but_keeps_this_one(client, user):
    client.force_login(user)
    current_key = client.session.session_key
    UserSession.objects.create(user=user, session_key=current_key)

    other_key = "b" * 32
    Session.objects.create(
        session_key=other_key, session_data="", expire_date=timezone.now() + timedelta(days=1)
    )
    UserSession.objects.create(user=user, session_key=other_key)

    response = client.post(
        CHANGE_PASSWORD,
        {
            "current_password": "correct-horse-battery-staple",
            "new_password": "a-new-strong-passphrase-99",
        },
        content_type="application/json",
    )
    assert response.status_code == 204

    assert not Session.objects.filter(pk=other_key).exists()
    assert not UserSession.objects.filter(session_key=other_key).exists()
    # The session that made the request survives -- it must still work.
    assert client.get(SESSIONS).status_code == 200


def test_changing_the_password_requires_the_current_one(client, user):
    client.force_login(user)
    UserSession.objects.create(user=user, session_key=client.session.session_key)

    response = client.post(
        CHANGE_PASSWORD,
        {"current_password": "wrong", "new_password": "a-new-strong-passphrase-99"},
        content_type="application/json",
    )
    assert response.status_code == 400
    user.refresh_from_db()
    assert user.check_password("correct-horse-battery-staple")


def test_password_change_is_audited(client, user):
    client.force_login(user)
    UserSession.objects.create(user=user, session_key=client.session.session_key)

    client.post(
        CHANGE_PASSWORD,
        {
            "current_password": "correct-horse-battery-staple",
            "new_password": "a-new-strong-passphrase-99",
        },
        content_type="application/json",
    )
    assert AuditEvent.objects.filter(action="user.password_changed").exists()


# -- removing a member revokes their sessions too -----------------------------


def test_removing_a_member_revokes_their_sessions(client, tenant_a, make_user, make_member):
    from accounts.models import Role

    owner = make_user("owner@acme.example")
    make_member(owner, tenant_a, Role.OWNER)
    target_user = make_user("bye@acme.example")
    membership = make_member(target_user, tenant_a, Role.MEMBER)

    session_key = "c" * 32
    Session.objects.create(
        session_key=session_key, session_data="", expire_date=timezone.now() + timedelta(days=1)
    )
    UserSession.objects.create(user=target_user, session_key=session_key)

    client.force_login(owner)
    response = client.delete(f"/api/v1/orgs/{tenant_a.slug}/settings/members/{membership.pk}")
    assert response.status_code == 204
    assert not Session.objects.filter(pk=session_key).exists()
    assert not UserSession.objects.filter(user=target_user).exists()


# -- idle / absolute expiry middleware ---------------------------------------


def test_the_idle_timeout_flushes_a_session_after_two_hours_of_silence(rf, user):
    request = rf.get("/api/v1/auth/mfa")
    request.user = user

    class FakeSession(dict):
        flushed = False

        def flush(self):
            self.flushed = True
            self.clear()

    request.session = FakeSession(
        {"_started_at": time.time() - 60, "_last_seen_at": time.time() - (2 * 60 * 60 + 1)}
    )

    SessionIdleTimeoutMiddleware(lambda req: "ok")(request)
    assert request.session.flushed is True


def test_the_absolute_cap_flushes_a_session_after_fourteen_days_even_if_active(rf, user):
    request = rf.get("/api/v1/auth/mfa")
    request.user = user

    class FakeSession(dict):
        flushed = False

        def flush(self):
            self.flushed = True
            self.clear()

    request.session = FakeSession(
        {
            "_started_at": time.time() - (14 * 24 * 60 * 60 + 1),
            "_last_seen_at": time.time() - 1,
        }
    )

    SessionIdleTimeoutMiddleware(lambda req: "ok")(request)
    assert request.session.flushed is True


def test_a_fresh_session_within_both_windows_is_left_alone(rf, user):
    request = rf.get("/api/v1/auth/mfa")
    request.user = user

    class FakeSession(dict):
        flushed = False

        def flush(self):
            self.flushed = True

    request.session = FakeSession({"_started_at": time.time(), "_last_seen_at": time.time()})

    SessionIdleTimeoutMiddleware(lambda req: "ok")(request)
    assert request.session.flushed is False
    assert "_last_seen_at" in request.session
