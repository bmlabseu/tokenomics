"""Invitations: the core path by which someone joins an existing tenant.

The plaintext token exists only in the link we hand out; the row stores a
digest, so a leaked database yields no usable invite.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from django.core import signing
from django.db import models, transaction
from django.utils import timezone

from accounts.models import Membership, Role, User
from tenants.models import Tenant

DEFAULT_TTL = timedelta(days=14)
SIGNING_SALT = "accounts.invites"

# An invited or SSO-provisioned user is a plain member. Elevating them is a
# separate, deliberate act by an admin -- never a side effect of joining.
DEFAULT_JOIN_ROLE = Role.MEMBER


class InvitationInvalid(Exception):
    """The token does not identify a usable invitation."""


class InvitationExpired(InvitationInvalid):
    pass


class InvitationUsed(InvitationInvalid):
    pass


class InvitationEmailMismatch(InvitationInvalid):
    pass


class Invitation(models.Model):
    """One offer to join one tenant, redeemable once."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=Role.choices, default=DEFAULT_JOIN_ROLE)

    # sha256 of the unsigned token. Unique, so a digest collision cannot make
    # one invitation redeem another.
    token_hash = models.CharField(max_length=64, unique=True)

    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    accepted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    invited_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="sent_invitations"
    )
    revoked_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "accounts"
        indexes = [models.Index(fields=["tenant", "email"])]

    def __str__(self) -> str:
        return f"{self.email} -> {self.tenant.slug} ({self.role})"

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_pending(self) -> bool:
        return self.accepted_at is None and self.revoked_at is None and not self.is_expired


def create_invitation(
    tenant: Tenant,
    email: str,
    *,
    invited_by: User | None = None,
    role: str = DEFAULT_JOIN_ROLE,
    ttl: timedelta = DEFAULT_TTL,
) -> tuple[Invitation, str]:
    """Create an invitation and return it with its one and only plaintext token."""
    raw = secrets.token_urlsafe(32)
    invitation = Invitation.objects.create(
        tenant=tenant,
        email=_normalise(email),
        role=role,
        token_hash=_digest(raw),
        invited_by=invited_by,
        expires_at=timezone.now() + ttl,
    )
    return invitation, _signer().sign(raw)


def resolve(token: str) -> Invitation:
    """Look up a pending invitation, or raise. Does not consume it."""
    try:
        raw = _signer().unsign(token)
    except signing.BadSignature as exc:
        # A tampered token never reaches the database.
        raise InvitationInvalid("invitation token is not valid") from exc

    try:
        invitation = Invitation.objects.select_related("tenant").get(token_hash=_digest(raw))
    except Invitation.DoesNotExist as exc:
        raise InvitationInvalid("invitation token is not valid") from exc

    if invitation.revoked_at is not None:
        raise InvitationInvalid("invitation was revoked")
    if invitation.accepted_at is not None:
        raise InvitationUsed("invitation has already been accepted")
    if invitation.is_expired:
        raise InvitationExpired("invitation has expired")
    return invitation


@transaction.atomic
def accept_invitation(token: str, user: User, *, require_email_match: bool = True) -> Membership:
    """Redeem a token and return the resulting membership."""
    invitation = resolve(token)

    if require_email_match and _normalise(user.email) != invitation.email:
        # A forwarded link must not enrol whoever happened to click it.
        raise InvitationEmailMismatch("invitation was issued to a different address")

    # The conditional update is the lock: two concurrent clicks race here, and
    # exactly one of them wins.
    claimed = Invitation.objects.filter(pk=invitation.pk, accepted_at__isnull=True).update(
        accepted_at=timezone.now(), accepted_by=user
    )
    if not claimed:
        raise InvitationUsed("invitation has already been accepted")

    membership, _ = Membership.objects.get_or_create(
        user=user,
        tenant=invitation.tenant,
        # An existing membership keeps its role; joining must never demote.
        defaults={"role": invitation.role, "source": Membership.Source.INVITE},
    )
    return membership


def revoke(invitation: Invitation) -> None:
    Invitation.objects.filter(pk=invitation.pk, accepted_at__isnull=True).update(
        revoked_at=timezone.now()
    )


def pending_for(tenant: Tenant):
    now = timezone.now()
    return Invitation.objects.filter(
        tenant=tenant, accepted_at__isnull=True, revoked_at__isnull=True, expires_at__gt=now
    )


def _signer() -> signing.Signer:
    return signing.Signer(salt=SIGNING_SALT)


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _normalise(email: str) -> str:
    return email.strip().lower()
