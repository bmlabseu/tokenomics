"""Tenant slug extraction, and session idle/absolute expiry.

Only extraction in `TenantMiddleware`. The authorisation decision is in
accounts.permissions, because middleware runs before DRF authentication and
cannot see an API-key caller.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from django.http import HttpRequest, HttpResponse


class TenantMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.get_response(request)

    def process_view(self, request: HttpRequest, view_func, view_args, view_kwargs):
        # Tenant identity comes from the URL, never from a query parameter or a
        # header. A bookmarkable, cache-key-safe path also removes the class of
        # bug where a stale "active tenant" in the session leaks one customer's
        # data into another's page.
        request.tenant_slug = view_kwargs.get("tenant_slug")
        request.tenant = None
        request.membership = None
        return None


class SessionIdleTimeoutMiddleware:
    """Enforces two clocks Django's own `SESSION_COOKIE_AGE` cannot express
    at once: a 2-hour idle timeout and a 14-day absolute cap from login.

    `SESSION_SAVE_EVERY_REQUEST = True` alone gives a sliding 14-day window
    with no absolute cap -- a session used every day never expires. This
    stamps both clocks into the session payload itself at login and checks
    both here, on every authenticated request, flushing (not merely
    expiring the cookie) the moment either is exceeded so the session is
    dead server-side immediately, not just once the browser notices.
    """

    IDLE_SECONDS = 60 * 60 * 2
    ABSOLUTE_SECONDS = 60 * 60 * 24 * 14

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            session = request.session
            now = time.time()
            started_at = session.get("_started_at")
            last_seen_at = session.get("_last_seen_at")

            if started_at is None:
                # A session predating this middleware, or one that never
                # went through accounts.sessions.track's login path (a test
                # client's force_login, for instance). Start both clocks now
                # rather than treating an unstamped session as already
                # expired.
                session["_started_at"] = now
            elif now - started_at > self.ABSOLUTE_SECONDS:
                session.flush()
                return self.get_response(request)

            if last_seen_at is not None and now - last_seen_at > self.IDLE_SECONDS:
                session.flush()
                return self.get_response(request)

            session["_last_seen_at"] = now

        return self.get_response(request)
