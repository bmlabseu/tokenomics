"""Projects resolved identities into `tenants.DeveloperIdentity`.

The spine (Account/User/UserAccount) is where resolution happens, but the OTLP
writer reads `DeveloperIdentity` -- so without this projection a developer the
ladder places is still invisible at ingest, and their spend lands in the
unassigned bucket forever.
"""

from __future__ import annotations

import logging

from identity.models import Account
from tenants.models import DeveloperIdentity

logger = logging.getLogger(__name__)

# An email is an email: the kind records where we first saw it, not a separate
# namespace. The writer matches on value across both, so which one we store is
# a provenance detail rather than a lookup key.
_KIND = {
    Account.Kind.EMAIL: DeveloperIdentity.Kind.ANTHROPIC_EMAIL,
    Account.Kind.VCS_LOGIN: DeveloperIdentity.Kind.VCS_LOGIN,
    Account.Kind.ANTHROPIC_ACCOUNT: DeveloperIdentity.Kind.ANTHROPIC_ACCOUNT,
}


def project(account: Account, developer, *, confirmed: bool = False) -> DeveloperIdentity | None:
    """Upsert the DeveloperIdentity row for one resolved account."""
    kind = _KIND.get(account.kind)
    if kind is None or developer is None:
        # SSO_SUBJECT has no DeveloperIdentity counterpart yet, and an
        # unresolved account has no developer to point at.
        return None

    value = (account.value or account.email or "").strip().lower()
    if not value:
        return None

    row, _ = DeveloperIdentity.objects.update_or_create(
        tenant_id=account.tenant_id,
        kind=kind,
        value=value,
        defaults={"developer": developer, "confirmed": confirmed},
    )
    return row


def retract(account: Account) -> int:
    """Drop the projection when an account is unlinked."""
    kind = _KIND.get(account.kind)
    if kind is None:
        return 0

    value = (account.value or account.email or "").strip().lower()
    deleted, _ = DeveloperIdentity.objects.filter(
        tenant_id=account.tenant_id, kind=kind, value=value
    ).delete()
    return deleted
