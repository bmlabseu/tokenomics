"""Per-developer ingest keys, issued during self-onboarding.

An ingest key grants append and nothing else, so handing one to the developer
who is about to paste it into their own settings is safe. Only the hash is
stored -- anywhere, including here. The plaintext exists in exactly one HTTP
response: the one that issued it. A reload after that shows the placeholder;
"Generate key" mints a replacement, which revokes the old one, so a machine
the developer already configured keeps working only until they rotate.
"""

from __future__ import annotations

from django.utils import timezone

from common import ingest_keys
from onboarding.agents.base import KEY_PLACEHOLDER
from tenants.models import IngestKey, Tenant

LABEL_PREFIX = "onboarding:"
LABEL_MAX_LENGTH = 100


def label_for(user) -> str:
    return f"{LABEL_PREFIX}{user.email}"[:LABEL_MAX_LENGTH]


def current_key(tenant: Tenant, user) -> tuple[str, bool]:
    """The key to render into snippets, and whether it is real.

    Issues one on first ask, when the developer has no active key yet. Once a
    key exists we return the placeholder rather than reading the plaintext
    back from anywhere: the plaintext is never stored, so there is nothing to
    read. Silently rotating instead would kill telemetry from a machine the
    developer already configured.
    """
    if _active(tenant, user).exists():
        return KEY_PLACEHOLDER, False

    return issue(tenant, user), True


def issue(tenant: Tenant, user) -> str:
    """Mint a fresh key for this developer, revoking their previous one."""
    for stale in _active(tenant, user):
        stale.revoked_at = timezone.now()
        stale.save(update_fields=["revoked_at"])
        ingest_keys.invalidate(stale.key_hash)

    _, raw = IngestKey.issue(tenant, label_for(user))
    return raw


def _active(tenant: Tenant, user):
    return IngestKey.objects.filter(tenant=tenant, label=label_for(user), revoked_at__isnull=True)
