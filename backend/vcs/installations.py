"""Creating, rotating and removing VCS installations.

The webhook secret is always generated here, server-side, never accepted from
whatever the admin typed into a form. A customer-typed secret is the kind of
string that gets reused across products; a generated one is unique per
installation and shown to the admin exactly once, which is what makes
`rotate_webhook_secret` a real answer to "our secret leaked" rather than a
cosmetic one.
"""

from __future__ import annotations

import secrets

from connectors.secrets import encrypt
from vcs.models import Installation

WEBHOOK_SECRET_BYTES = 32


class AlreadyBound(Exception):
    """This (provider, external_id) is already connected to another tenant."""


def generate_webhook_secret() -> str:
    return secrets.token_urlsafe(WEBHOOK_SECRET_BYTES)


def bind_or_conflict(tenant, provider: str, external_id: str) -> Installation | None:
    """The existing installation for this tenant, or None if there is none yet.

    Raises `AlreadyBound` when the (provider, external_id) pair already
    belongs to a *different* tenant -- the same GitHub App installation, GitLab
    account or Bitbucket workspace cannot be double-booked across two
    organisations, and the caller must never learn which one holds it.
    """
    existing = Installation.objects.filter(provider=provider, external_id=external_id).first()
    if existing is None:
        return None
    if existing.tenant_id != tenant.pk:
        raise AlreadyBound(f"{provider}:{external_id} is already connected to another tenant")
    return existing


def create_installation(
    tenant,
    *,
    provider: str,
    external_id: str,
    credentials: str,
    webhook_secret: str,
    display_name: str = "",
    created_by=None,
) -> Installation:
    return Installation.objects.create(
        tenant=tenant,
        provider=provider,
        external_id=external_id,
        credentials_encrypted=encrypt(credentials),
        webhook_secret_encrypted=encrypt(webhook_secret),
        display_name=display_name,
        created_by=created_by,
    )


def rotate_webhook_secret(installation: Installation) -> str:
    """Replace the stored secret and return the new plaintext, once.

    The old secret stops verifying the instant this saves: `webhooks/*.py`
    decrypts the current row on every delivery, so there is no window where
    both the old and new secret work.
    """
    secret = generate_webhook_secret()
    installation.webhook_secret_encrypted = encrypt(secret)
    installation.save(update_fields=["webhook_secret_encrypted"])
    return secret


def remove_installation(installation: Installation) -> None:
    """Delete the installation. `Repository.installation` is `SET_NULL`, so its
    repositories and their pull requests survive -- only the credential and
    the ability to collect more or verify new webhooks go away."""
    installation.delete()
