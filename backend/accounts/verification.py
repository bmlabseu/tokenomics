"""Email verification: a signed link, not a database row.

Deliberately lighter than `accounts.invites`. An invitation grants a role in a
tenant, so redeeming it exactly once and being able to revoke it early both
matter -- hence a stored, hashed token there. Verifying an address only ever
flips one timestamp forward, and doing it twice is harmless, so there is
nothing here worth a table: `TimestampSigner` carries the user id and an
expiry, and re-sending simply signs a new one. Nothing to revoke, because
nothing is granted.
"""

from __future__ import annotations

from datetime import timedelta

from django.core import signing
from django.utils import timezone

from accounts.models import User

SIGNING_SALT = "accounts.verification"
TTL = timedelta(hours=48)


class VerificationInvalid(Exception):
    """The token does not identify a verifiable account."""


class VerificationExpired(VerificationInvalid):
    pass


def issue_token(user: User) -> str:
    return signing.TimestampSigner(salt=SIGNING_SALT).sign(str(user.pk))


def verify(token: str) -> User:
    """Confirm the address the token was issued for. Idempotent."""
    signer = signing.TimestampSigner(salt=SIGNING_SALT)
    try:
        raw = signer.unsign(token, max_age=TTL)
    except signing.SignatureExpired as exc:
        raise VerificationExpired("verification link has expired") from exc
    except signing.BadSignature as exc:
        raise VerificationInvalid("verification link is not valid") from exc

    try:
        user = User.objects.get(pk=raw)
    except (User.DoesNotExist, ValueError, TypeError) as exc:
        raise VerificationInvalid("verification link is not valid") from exc

    if user.email_verified_at is None:
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])
    return user
