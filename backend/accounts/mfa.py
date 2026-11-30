"""TOTP, built directly on allauth.mfa's storage and crypto, not its views.

This product's login flow is a custom identifier-first JSON API --
`accounts.views`'s own module docstring says allauth's HTML password/signup
views are deliberately not mounted, because they would bypass the realm
check and tenant provisioning. The same is true of allauth's MFA *views*:
its template-based "enter your code" stage assumes allauth's own login view
put you there. What is reused here is only `Authenticator` (the encrypted-
at-rest storage) and the `TOTP`/`validate_totp_code` primitives -- the
actual verification math -- via allauth's `mfa.totp.internal.auth` module.
That module has no public/stable API guarantee, but it is a handful of pure
functions unlikely to move under a patch release, and re-implementing HOTP/TOTP
ourselves would be exactly the kind of security-sensitive code this codebase
should not be writing twice.
"""

from __future__ import annotations

import urllib.parse

from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP as _TOTP
from allauth.mfa.totp.internal.auth import (
    clear_totp_secret,
    get_totp_secret,
    validate_totp_code,
)

ISSUER = "Tokenomics"


def is_enabled(user) -> bool:
    return Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).exists()


def get_authenticator(user) -> Authenticator | None:
    return Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).first()


def provisioning_secret() -> str:
    """A per-session secret for an enrolment in progress. Stable across
    repeated calls within the same session, so refreshing the enrolment
    screen does not invalidate a QR code already scanned."""
    return get_totp_secret()


def otpauth_url(email: str, secret: str) -> str:
    """The `otpauth://` URI any authenticator app accepts, whether scanned as
    a QR code or entered by hand -- rendering an actual QR image would pull in
    a QR-encoding dependency (or a hand-rolled encoder, which is not
    something to write under time pressure for a security feature); every
    authenticator app also accepts pasting or typing this URI in directly,
    so the SPA renders it as selectable text plus the raw secret rather than
    an image.
    """
    label = urllib.parse.quote(f"{ISSUER}:{email}")
    issuer = urllib.parse.quote(ISSUER)
    return f"otpauth://totp/{label}?secret={secret}&issuer={issuer}"


def confirm(request, user, code: str) -> bool:
    """Verify `code` against the session-pending secret and, if it checks
    out, persist it as `user`'s TOTP authenticator. Leaves nothing behind on
    a bad code -- the pending secret stays in the session so the caller can
    simply try again with the same QR code."""
    secret = get_totp_secret()
    if not validate_totp_code(secret, code):
        return False
    _TOTP.activate(user, secret)
    clear_totp_secret(request)
    return True


def deactivate(user) -> bool:
    authenticator = get_authenticator(user)
    if authenticator is None:
        return False
    authenticator.delete()
    return True


def verify_login_code(user, code: str) -> bool:
    """Check a code against an *already-enrolled* authenticator -- the login
    gate, not the enrolment flow."""
    authenticator = get_authenticator(user)
    if authenticator is None:
        return False
    valid = _TOTP(authenticator).validate_code(code)
    if valid:
        authenticator.record_usage()
    return valid
