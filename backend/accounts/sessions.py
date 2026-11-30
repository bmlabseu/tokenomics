"""Tracking and revoking a user's Django sessions.

See `UserSession`'s docstring for why the tracking row exists at all.
"""

from __future__ import annotations

from importlib import import_module

from django.conf import settings

from accounts.models import UserSession

# `SESSION_ENGINE` is `cached_db` in production (`config/settings/base.py`):
# a session row lives in Postgres *and* in a cache entry the engine keeps in
# sync on every load/save/delete. Deleting the `django_session` row directly
# through the ORM -- `Session.objects.filter(pk=...).delete()` -- leaves that
# cache entry behind, so a request already holding the cookie keeps
# authenticating against the stale cached copy until it expires on its own.
# Exactly the "positive cache" bug `accounts.authentication`'s own comment
# describes for read API keys; the fix is the same shape: go through the
# engine's own store, whose `delete()` clears both layers together.
_engine = import_module(settings.SESSION_ENGINE)


def _store(session_key: str):
    return _engine.SessionStore(session_key)


def track(request, user) -> None:
    """Record (or refresh) the session that just authenticated as `user`.

    Called right after `django.contrib.auth.login()` -- `login()` cycles the
    session key for fixation safety, so this must run after it, never before,
    or the row would index a key the session no longer uses.
    """
    if not request.session.session_key:
        request.session.save()
    UserSession.objects.update_or_create(
        session_key=request.session.session_key,
        defaults={
            "user": user,
            "user_agent": request.META.get("HTTP_USER_AGENT", "")[:300],
            "ip_address": request.META.get("REMOTE_ADDR") or None,
        },
    )


def revoke(user_session: UserSession) -> None:
    """Kill the session immediately, not just the tracking row -- and not
    just the database row either; see the module docstring."""
    _store(user_session.session_key).delete()
    user_session.delete()


def revoke_all(user, *, keep_session_key: str | None = None) -> int:
    """Revoke every one of `user`'s sessions, optionally sparing one.

    `keep_session_key` is for a password change: the session that just
    changed the password stays alive, everything else the account was
    logged into does not.
    """
    query = UserSession.objects.filter(user=user)
    if keep_session_key:
        query = query.exclude(session_key=keep_session_key)

    keys = list(query.values_list("session_key", flat=True))
    for key in keys:
        _store(key).delete()
    return query.delete()[0]
