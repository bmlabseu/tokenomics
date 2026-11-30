"""The identity surface other apps call. Import from here, not from the internals.

Everything below is person-side. A production agent's identity is declared, so
none of it applies to agent spend.
"""

from __future__ import annotations

from datetime import datetime

from identity import teams
from identity.didgen import domain_id
from identity.models import UNASSIGNED, Account, Method, UnresolvedIdentity, User, UserAccount
from identity.resolution import (
    LinkConflict,
    confirm,
    decode_noreply,
    ensure_account,
    find_account,
    link,
    record_pair,
    record_pairs,
    resolve,
    resolve_pending,
    unlink,
)
from identity.teams import enroll
from tenants.models import Developer, Team, Tenant


def user_for(tenant: Tenant, kind: str, value: str, *, source: str = "") -> User | None:
    """The person behind one observed identifier, or None when unresolved."""
    account = find_account(tenant, kind, value, source=source)
    if account is None:
        return None
    row = UserAccount.objects.filter(account=account).select_related("user").first()
    return row.user if row else None


def user_for_email(tenant: Tenant, email: str) -> User | None:
    return user_for(tenant, Account.Kind.EMAIL, email)


def user_for_login(tenant: Tenant, login: str, *, source: str = "github") -> User | None:
    return user_for(tenant, Account.Kind.VCS_LOGIN, login, source=source)


def observe(tenant: Tenant, *, kind: str, value: str, **attrs) -> Account:
    """Record an identifier and try to place it. Safe to call on every event."""
    account = ensure_account(tenant, kind=kind, value=value, **attrs)
    resolve(account)
    return account


def developer_for(user: User | None) -> Developer | None:
    """The reporting row facts still point at. None when nobody was resolved."""
    return user.developer if user else None


def developer_for_email(tenant: Tenant, email: str) -> Developer | None:
    return developer_for(user_for_email(tenant, email))


def team_for(user: User | None, at: datetime) -> Team | None:
    """The team as of the fact's timestamp -- never as of now."""
    return teams.team_at(user, at) if user else None


def team_key_for(user: User | None, at: datetime) -> str:
    return teams.team_key_at(user, at) if user else UNASSIGNED


__all__ = [
    "UNASSIGNED",
    "Account",
    "LinkConflict",
    "Method",
    "UnresolvedIdentity",
    "User",
    "UserAccount",
    "confirm",
    "decode_noreply",
    "developer_for",
    "developer_for_email",
    "domain_id",
    "enroll",
    "ensure_account",
    "find_account",
    "link",
    "observe",
    "record_pair",
    "record_pairs",
    "resolve",
    "resolve_pending",
    "team_for",
    "team_key_for",
    "teams",
    "unlink",
    "user_for",
    "user_for_email",
    "user_for_login",
]
