"""Audit for account-security actions that have no natural tenant scope.

`audit.record` requires `request.tenant`, set by `HasTenantAccess` for
routes mounted under `orgs/<slug>/...`. MFA enrolment, password changes and
session revocation are account actions mounted under `/api/v1/auth/`, with
no tenant slug in the URL at all -- there is no single "right" tenant for
"this person turned on two-factor".

Scoping the event to the caller's active membership (falling back to their
first one) is the same choice `onboarding.MeView` already makes for "the
organisation this request is about" when nothing in the URL says so.
Recording nothing at all is worse: a security action a DPA later asks about
should be findable from *some* organisation's audit trail, not silently
absent because the action itself did not belong to one.
"""

from __future__ import annotations

from accounts.models import Membership
from audit.record import record as _record


def record_for_user(request, action: str, target, **kwargs):
    """Like `audit.record`, but resolves `request.tenant` from the caller's
    own memberships first. A user with no membership at all (a state that
    should not exist post-onboarding, but is not a crash) produces no row."""
    user = request.user
    active_slug = request.session.get("active_tenant")

    membership = None
    if active_slug:
        membership = (
            Membership.objects.filter(user=user, tenant__slug=active_slug)
            .select_related("tenant")
            .first()
        )
    if membership is None:
        membership = (
            Membership.objects.filter(user=user).select_related("tenant").order_by("id").first()
        )
    if membership is None:
        return None

    request.tenant = membership.tenant
    return _record(request, action, target, **kwargs)
