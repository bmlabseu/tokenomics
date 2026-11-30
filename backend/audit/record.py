"""The one door every privileged view writes an event through.

`record` never swallows a failure: a write that can be lost silently is not an
audit trail, so this raises exactly as any other model save would, and a view
that calls it inside a transaction gets rollback for free.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from django.db import models

from audit.models import AuditEvent
from common import request_id as request_ctx

# Any key whose lower-cased name contains one of these words is masked before
# it reaches the row, so a mis-called helper can never put a credential in the
# trail -- the check is on the key, not on a caller's judgement about the value.
# No bare "raw": it over-masked unrelated fields like raw_event_retention_days,
# and every real secret it caught (raw_key) is already covered by "key".
SECRET_FIELDS = frozenset({"token", "secret", "key", "password", "credentials"})
MASK = "***"

# Scalars only. A structured value would let a caller pass raw serializer
# output through, which is exactly the shape a secret hides inside.
_SCALAR_TYPES = (str, int, float, bool, type(None))


class Action(models.TextChoices):
    """The vocabulary every instrumented view writes with.

    Keep these spellings verbatim -- plans 016-020 reference them by name when
    they instrument the views that do not exist yet.
    """

    POLICY_CHANGED = "policy.changed", "Policy changed"
    INVITATION_CREATED = "member.invited", "Member invited"
    INVITATION_REVOKED = "member.invitation_revoked", "Invitation revoked"  # plan 019
    MEMBER_ROLE_CHANGED = "member.role_changed", "Member role changed"  # plan 019
    MEMBER_REMOVED = "member.removed", "Member removed"  # plan 019
    INGEST_KEY_ROTATED = "ingest_key.rotated", "Ingest key rotated"
    READ_API_KEY_ISSUED = "read_api_key.issued", "Read API key issued"  # plan 019
    READ_API_KEY_REVOKED = "read_api_key.revoked", "Read API key revoked"  # plan 019
    IDENTITY_CONFIRMED = "identity.confirmed", "Identity confirmed"
    IDENTITY_UNLINKED = "identity.unlinked", "Identity unlinked"
    DOMAIN_ADDED = "identity.domain_added", "Domain added"
    DOMAIN_REMOVED = "identity.domain_removed", "Domain removed"
    REPORTING_OBJECTION_SET = (
        "developer.reporting_objection_set",
        "Reporting objection set",
    )  # plan 017
    CONNECTOR_CREATED = "connector.created", "Connector created"  # plan 016
    CONNECTOR_DELETED = "connector.deleted", "Connector deleted"  # plan 016
    PERIOD_CLOSED = "attribution.period_closed", "Period closed"  # plan 018
    INSTALLATION_CREATED = "vcs.installation_created", "Installation created"  # plan 020
    INSTALLATION_REMOVED = "vcs.installation_removed", "Installation removed"  # plan 020
    # Consumed by the commercial overlay's billing and SSO plugins; core never
    # writes these itself, but the vocabulary lives here so every deployment's
    # audit trail spells one action one way.
    BILLING_CHECKOUT_CREATED = "billing.checkout_created", "Billing checkout created"
    BILLING_PORTAL_OPENED = "billing.portal_opened", "Billing portal opened"
    TRIAL_STARTED = "billing.trial_started", "Trial started"
    TRIAL_EXPIRED = "billing.trial_expired", "Trial expired"
    SUBSCRIPTION_SUSPENDED = "billing.subscription_suspended", "Subscription suspended"
    SUBSCRIPTION_STATUS_CHANGED = (
        "billing.subscription_status_changed",
        "Subscription status changed",
    )
    SSO_CONNECTION_CHANGED = "sso.connection_changed", "SSO connection changed"
    INSTALLATION_SECRET_ROTATED = (
        "vcs.installation_secret_rotated",
        "Installation secret rotated",
    )  # plan 020
    NOTIFICATION_TARGET_CREATED = "notification_target.created", "Notification target created"
    NOTIFICATION_TARGET_DELETED = "notification_target.deleted", "Notification target deleted"
    BUDGET_RULE_CREATED = "budget_rule.created", "Budget rule created"
    BUDGET_RULE_UPDATED = "budget_rule.updated", "Budget rule updated"
    BUDGET_RULE_DELETED = "budget_rule.deleted", "Budget rule deleted"
    VENDOR_PLAN_CREATED = "vendor_plan.created", "Vendor plan created"
    VENDOR_PLAN_UPDATED = "vendor_plan.updated", "Vendor plan updated"
    VENDOR_PLAN_DELETED = "vendor_plan.deleted", "Vendor plan deleted"
    RECOMMENDATION_STATUS_CHANGED = (
        "recommendation.status_changed",
        "Recommendation status changed",
    )
    MFA_TOTP_ENABLED = "mfa.totp_enabled", "TOTP enabled"
    MFA_TOTP_DISABLED = "mfa.totp_disabled", "TOTP disabled"
    PASSWORD_CHANGED = "user.password_changed", "Password changed"
    SESSION_REVOKED = "user.session_revoked", "Session revoked"
    DEVELOPER_ERASED = "developer.erased", "Developer erased"  # plan (GDPR erasure)


def _scrub_value(key: str, value):
    if any(word in key.lower() for word in SECRET_FIELDS):
        return MASK
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, _SCALAR_TYPES):
        return value
    # Anything else (a list, a dict, a model instance) is dropped rather than
    # guessed at -- `before`/`after` are scalar-only by design; a future action
    # that needs more must extend this deliberately, with a masking test.
    return None


def _scrub(mapping: dict | None) -> dict | None:
    if mapping is None:
        return None
    return {key: _scrub_value(key, value) for key, value in mapping.items()}


def record(
    request, action: str, target, *, target_id: str = "", before=None, after=None
) -> AuditEvent:
    """Write one event for the action `request.user` just performed on `request.tenant`.

    `before`/`after` take dicts of scalar fields only; anything whose key
    names a secret is masked, so a mis-called helper can never put a key or
    token into the trail.
    """
    if isinstance(target, str):
        target_type = target
    else:
        target_type = type(target).__name__
        if not target_id:
            target_id = str(target.pk)

    return AuditEvent.objects.create(
        tenant=request.tenant,
        actor=request.user if getattr(request.user, "pk", None) else None,
        actor_label=getattr(request.user, "email", "") or str(request.user),
        action=action,
        target_type=target_type,
        target_id=target_id,
        before=_scrub(before),
        after=_scrub(after),
        # `RequestIdMiddleware` sets `request.request_id` for every real HTTP
        # request; the contextvar is the fallback for a caller that has some
        # other object standing in for `request` but ran inside the same
        # request lifecycle (the contextvar is set regardless of what the
        # local variable is named).
        request_id=getattr(request, "request_id", None) or request_ctx.request_id.get(),
    )
