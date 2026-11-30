"""The resolution ladder over the identity spine.

Rungs in order: VCS commit-author pairing, SAML external identities, exact
email, noreply decoding, local-part heuristic. Each records which rung matched,
because a number attributed by a guess and one attributed by GitHub's own
verified-email mapping are different claims. Nothing here merges silently.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import F
from django.db.models.functions import Lower

from identity import bots, didgen
from identity.models import (
    CONFIDENCE,
    Account,
    Method,
    UnresolvedIdentity,
    User,
    UserAccount,
    VerifiedDomain,
)
from tenants.models import Developer, Tenant

logger = logging.getLogger(__name__)

# `12345+octocat@users.noreply.github.com` and the older `octocat@users.noreply...`.
NOREPLY = re.compile(
    r"^(?:\d+\+)?(?P<login>[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)"
    r"@users\.noreply\.github\.com$"
)

_CASE_INSENSITIVE_KINDS = frozenset(
    {Account.Kind.EMAIL, Account.Kind.VCS_LOGIN, Account.Kind.SSO_SUBJECT}
)

# One entity name per kind, or the same identity would get two domain ids.
_ENTITY = {
    Account.Kind.EMAIL: "EmailIdentity",
    Account.Kind.VCS_LOGIN: "VcsAccount",
    Account.Kind.SSO_SUBJECT: "SsoSubject",
    Account.Kind.ANTHROPIC_ACCOUNT: "AnthropicAccount",
}


@dataclass(frozen=True)
class Resolution:
    user: User
    method: str
    confidence: float
    evidence: dict = field(default_factory=dict)
    # A weak rung proposes; it must never write a link on its own.
    propose_only: bool = False


class LinkConflict(Exception):
    """An admin's choice disagrees with an equal-or-stronger existing link.

    Raised rather than returning the existing link: a caller that asked to
    place an account on Bob and got Alice back has been told "yes" to a
    question it did not ask.
    """

    def __init__(self, account, kept_user_id: int, rejected_user_id: int):
        super().__init__(f"account {account.pk} is already linked to user {kept_user_id}")
        self.account = account
        self.kept_user_id = kept_user_id
        self.rejected_user_id = rejected_user_id


def normalize(kind: str, value: str) -> str:
    value = value.strip()
    return value.lower() if kind in _CASE_INSENSITIVE_KINDS else value


def decode_noreply(email: str) -> str | None:
    match = NOREPLY.match(email.strip())
    return match.group("login").lower() if match else None


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def ensure_account(
    tenant: Tenant,
    *,
    kind: str,
    value: str,
    source: str = "",
    connection_id: int = 0,
    email: str = "",
    user_name: str = "",
    full_name: str = "",
    organization: str = "",
    pair_method: str = "",
    api_type: str = "",
    is_bot: bool | None = None,
) -> Account:
    """Upsert one observed identity. Idempotent on (tenant, source, kind, value)."""
    value = normalize(kind, value)
    if not value:
        raise ValueError("an account needs a value")

    # An address is not provider-specific; scoping it by source would split one
    # person into one account per system they appear in.
    if kind == Account.Kind.EMAIL:
        source = ""
        connection_id = 0
        email = value

    if is_bot is None:
        is_bot = bots.classify(
            login=user_name or (value if kind == Account.Kind.VCS_LOGIN else ""),
            email=email or (value if kind == Account.Kind.EMAIL else ""),
            api_type=api_type,
        )

    defaults = {
        "domain_id": didgen.domain_id(
            source or "tokenomics", _ENTITY[kind], connection_id, kind, value
        ),
        "connection_id": connection_id,
        "is_bot": is_bot,
    }
    # Blank incoming attributes must not erase what an earlier, richer
    # observation of the same identity already recorded.
    for name, incoming in (
        ("email", email),
        ("user_name", normalize(Account.Kind.VCS_LOGIN, user_name) if user_name else ""),
        ("full_name", full_name),
        ("organization", organization),
        ("pair_method", pair_method),
    ):
        if incoming:
            defaults[name] = incoming

    account, _ = Account.objects.update_or_create(
        tenant=tenant,
        source=source,
        kind=kind,
        value=value,
        defaults=defaults,
    )
    return account


def find_account(tenant: Tenant, kind: str, value: str, *, source: str = "") -> Account | None:
    value = normalize(kind, value)
    if not value:
        return None
    query = (
        Account.objects.filter(tenant=tenant, kind=kind)
        .annotate(v=Lower("value"))
        .filter(v=value.lower())
    )
    if kind != Account.Kind.EMAIL and source:
        query = query.filter(source=source)
    return query.first()


# ---------------------------------------------------------------------------
# Ladder
# ---------------------------------------------------------------------------


def _linked_user(account: Account | None) -> User | None:
    if account is None:
        return None
    return getattr(getattr(account, "link", None), "user", None)


def _peer(account: Account) -> Account | None:
    """The other half of a recorded pairing."""
    if account.kind == Account.Kind.EMAIL:
        if account.user_name:
            return find_account(account.tenant, Account.Kind.VCS_LOGIN, account.user_name)
        return None
    if account.email:
        return find_account(account.tenant, Account.Kind.EMAIL, account.email)
    return None


def by_vcs_commit_pair(account: Account) -> Resolution | None:
    """GitHub already solved git-email -> account using verified emails we cannot see."""
    if account.pair_method != Method.VCS_COMMIT_PAIR:
        return None
    user = _linked_user(_peer(account))
    if user is None:
        return None
    return Resolution(
        user=user,
        method=Method.VCS_COMMIT_PAIR,
        confidence=CONFIDENCE[Method.VCS_COMMIT_PAIR],
        evidence={"paired_with": account.user_name or account.email},
    )


def by_saml_external(account: Account) -> Resolution | None:
    if account.pair_method != Method.SAML_EXTERNAL:
        return None
    user = _linked_user(_peer(account))
    if user is None:
        return None
    return Resolution(
        user=user,
        method=Method.SAML_EXTERNAL,
        confidence=CONFIDENCE[Method.SAML_EXTERNAL],
        evidence={"paired_with": account.user_name or account.email},
    )


def by_exact_email(account: Account) -> Resolution | None:
    address = (account.value if account.kind == Account.Kind.EMAIL else account.email).strip()
    if not address:
        return None

    if account.kind != Account.Kind.EMAIL:
        user = _linked_user(find_account(account.tenant, Account.Kind.EMAIL, address))
        if user is not None:
            return Resolution(
                user=user,
                method=Method.EXACT_EMAIL,
                confidence=CONFIDENCE[Method.EXACT_EMAIL],
                evidence={"email": address},
            )

    user = (
        User.objects.filter(tenant=account.tenant)
        .annotate(e=Lower("primary_email"))
        .filter(e=address.lower())
        .first()
    )
    if user is None:
        return None
    return Resolution(
        user=user,
        method=Method.EXACT_EMAIL,
        confidence=CONFIDENCE[Method.EXACT_EMAIL],
        evidence={"email": address},
    )


def by_noreply(account: Account) -> Resolution | None:
    address = account.value if account.kind == Account.Kind.EMAIL else account.email
    login = decode_noreply(address or "")
    if not login:
        return None
    user = _linked_user(find_account(account.tenant, Account.Kind.VCS_LOGIN, login))
    if user is None:
        return None
    return Resolution(
        user=user,
        method=Method.NOREPLY,
        confidence=CONFIDENCE[Method.NOREPLY],
        evidence={"login": login},
    )


def verified_domains(tenant: Tenant) -> set[str]:
    return {
        domain.lower()
        for domain in VerifiedDomain.objects.filter(
            tenant=tenant, verified_at__isnull=False
        ).values_list("domain", flat=True)
    }


def by_local_part(account: Account) -> Resolution | None:
    """Propose only. Two people called `victor` on one domain is not rare enough."""
    address = (account.value if account.kind == Account.Kind.EMAIL else account.email).strip()
    if "@" not in address:
        return None
    local, _, domain = address.lower().partition("@")
    domains = verified_domains(account.tenant)
    if domain not in domains:
        return None

    candidates = [
        user
        for user in User.objects.filter(
            tenant=account.tenant, primary_email__istartswith=f"{local}@"
        )
        if user.primary_email.lower().partition("@")[2] in domains
    ]
    if len(candidates) != 1:
        return None
    return Resolution(
        user=candidates[0],
        method=Method.LOCAL_PART,
        confidence=CONFIDENCE[Method.LOCAL_PART],
        evidence={"local_part": local, "domain": domain},
        propose_only=True,
    )


LADDER = (by_vcs_commit_pair, by_saml_external, by_exact_email, by_noreply, by_local_part)


# ---------------------------------------------------------------------------
# Linking
# ---------------------------------------------------------------------------


def _invalidate_writer_cache(account: Account) -> None:
    """Drop the writer's cached developer lookup for this identity.

    The writer negatively caches for ten minutes, so without this a developer
    the ladder just placed keeps landing in the unassigned bucket until the TTL
    expires.
    """
    from otlp.enrich import invalidate_developer

    invalidate_developer(str(account.tenant_id), account.value, account.email)


def _project_to_writer(account: Account, user: User, *, confirmed: bool) -> None:
    """Publish the link into the table the OTLP writer actually reads.

    The spine resolves identity; DeveloperIdentity is what enrichment queries.
    Without this the ladder places a developer and the writer never sees them.
    """
    from identity import writeback

    writeback.project(account, user.developer, confirmed=confirmed)
    _invalidate_writer_cache(account)


def _retract_from_writer(account: Account) -> None:
    from identity import writeback

    writeback.retract(account)
    _invalidate_writer_cache(account)


@dataclass(frozen=True)
class _LinkDecision:
    """What the locked read-then-write decided, without acting on a conflict.

    Exactly one of the two is set. `row` is the link now in effect --
    unchanged if an existing link was kept, freshly written otherwise.
    `conflicting` is the existing link that could not be replaced; deciding
    what that means (return it quietly, or raise) is `link()`'s job, done
    after this function's transaction has already committed.
    """

    row: UserAccount | None = None
    conflicting: UserAccount | None = None


@transaction.atomic
def _link_locked(
    account: Account,
    user: User,
    method: str,
    confidence: float,
    confirmed: bool,
    evidence: dict | None,
) -> _LinkDecision:
    """The row-locked read-then-write. Never raises.

    The webhook path (convert.pull_request -> identity.resolve) and the
    Celery sweep (resolve_pending) can resolve the same account at once;
    without this lock two interleaved calls can each read "no existing link"
    and a weaker rung can win the write. Scoped to just the lock and the
    write -- and never recording the conflict evidence itself -- so this
    transaction commits (and the lock releases) before `link()` decides
    whether to raise. A write made in the same transaction as a subsequent
    raise would be undone by that transaction's own rollback before the
    caller ever saw it.
    """
    Account.objects.select_for_update().filter(pk=account.pk).first()

    existing = UserAccount.objects.filter(account=account).first()
    if existing is not None:
        keeps = existing.confirmed or existing.confidence >= confidence
        if existing.user_id != user.pk and keeps:
            return _LinkDecision(conflicting=existing)
        if existing.user_id == user.pk and keeps:
            return _LinkDecision(row=existing)

    row = UserAccount.objects.update_or_create(
        account=account,
        defaults={
            "user": user,
            "method": method,
            "confidence": confidence,
            "confirmed": confirmed,
            "evidence": evidence or {},
        },
    )[0]
    _project_to_writer(account, user, confirmed=confirmed)
    return _LinkDecision(row=row)


def link(
    account: Account,
    user: User,
    method: str,
    *,
    confidence: float | None = None,
    confirmed: bool = False,
    evidence: dict | None = None,
    on_conflict: str = "keep",
) -> UserAccount:
    """Attach an account to a person, or keep the stronger existing link.

    An equal-or-weaker rung never overrides an existing link, and a link that
    disagrees is recorded as evidence rather than silently flipped -- unless
    `on_conflict="raise"`, which is what `confirm()` uses: an admin's own
    choice must never be silently answered with somebody else's link.

    Deliberately not wrapped in its own transaction: the locked decision runs
    in `_link_locked`, and the conflict evidence below is written in whatever
    transaction the caller is already in (or none), *then* this function
    raises -- so the write survives however far up the call stack the
    exception unwinds.
    """
    confidence = CONFIDENCE[method] if confidence is None else confidence
    decision = _link_locked(account, user, method, confidence, confirmed, evidence)

    if decision.conflicting is not None:
        existing = decision.conflicting
        _record_unresolved(
            account,
            evidence={
                "conflict": {
                    "kept_user": existing.user_id,
                    "rejected_user": user.pk,
                    "rejected_method": method,
                }
            },
        )
        if on_conflict == "raise":
            raise LinkConflict(account, existing.user_id, user.pk)
        return existing

    return decision.row


@transaction.atomic
def resolve(account: Account) -> UserAccount | None:
    """Run the ladder over one account. Never creates a person."""
    if account.is_bot:
        return None
    # Same lock as link(): serialises concurrent resolutions of one account.
    Account.objects.select_for_update().filter(pk=account.pk).first()
    existing = UserAccount.objects.filter(account=account).first()
    if existing is not None and existing.confirmed:
        return existing

    for rung in LADDER:
        found = rung(account)
        if found is None:
            continue
        if found.propose_only:
            _record_unresolved(account, evidence=found.evidence, proposal=found)
            return None
        return link(account, found.user, found.method, evidence=found.evidence)

    _record_unresolved(account, evidence={"kind": account.kind, "value": account.value})
    return None


def resolve_pending(tenant: Tenant, *, limit: int = 5000) -> int:
    accounts = Account.objects.filter(tenant=tenant, is_bot=False, link__isnull=True)[:limit]
    return sum(1 for account in accounts if resolve(account) is not None)


def _record_unresolved(
    account: Account, *, evidence: dict | None = None, proposal: Resolution | None = None
) -> UnresolvedIdentity:
    row, _ = UnresolvedIdentity.objects.get_or_create(account=account)
    # Read-modify-write on a plain int loses updates under concurrent callers;
    # an atomic F() expression does not.
    UnresolvedIdentity.objects.filter(pk=row.pk).update(attempts=F("attempts") + 1)
    row.refresh_from_db(fields=["attempts"])
    if evidence:
        row.evidence = {**row.evidence, **evidence}
    if proposal is not None:
        row.proposed_user = proposal.user
        row.proposed_method = proposal.method
        row.proposed_confidence = proposal.confidence
    row.save(update_fields=["evidence", "proposed_user", "proposed_method", "proposed_confidence"])
    return row


def confirm(unresolved: UnresolvedIdentity, user: User | None = None) -> UserAccount:
    """Apply a proposal, or an admin's own choice. This is the only rung that merges."""
    target = user or unresolved.proposed_user
    if target is None:
        raise ValueError("nothing to confirm")
    link_row = link(
        unresolved.account,
        target,
        Method.MANUAL,
        confirmed=True,
        evidence={"from_proposal": unresolved.proposed_method or None},
        on_conflict="raise",
    )
    # Only reached when link() did not raise: the row is for `target`, so the
    # ambiguity is genuinely settled and the queue row can go. If it raised,
    # the row stays -- the conflict is still visible in the console.
    unresolved.delete()
    return link_row


def unlink(account: Account) -> None:
    """Split an account back out. Always possible, by design."""
    UserAccount.objects.filter(account=account).delete()
    # The projection and a positive cache entry both outlive the link otherwise.
    _retract_from_writer(account)


# ---------------------------------------------------------------------------
# Pair harvesting -- the two rungs that can create a person
# ---------------------------------------------------------------------------


@transaction.atomic
def record_pair(
    tenant: Tenant,
    *,
    email: str,
    login: str,
    method: str,
    source: str = "github",
    connection_id: int = 0,
    full_name: str = "",
    api_type: str = "",
) -> User | None:
    """Record an authoritative (email, login) pairing and place both sides.

    Returns None for bots: a machine identity gets an account and no person.
    """
    email = normalize(Account.Kind.EMAIL, email)
    login = normalize(Account.Kind.VCS_LOGIN, login)
    if not email or not login:
        return None

    is_bot = bots.classify(login=login, email=email, api_type=api_type)

    login_account = ensure_account(
        tenant,
        kind=Account.Kind.VCS_LOGIN,
        value=login,
        source=source,
        connection_id=connection_id,
        email=email,
        user_name=login,
        full_name=full_name,
        pair_method=method,
        is_bot=is_bot,
    )
    email_account = ensure_account(
        tenant,
        kind=Account.Kind.EMAIL,
        value=email,
        user_name=login,
        full_name=full_name,
        pair_method=method,
        is_bot=is_bot,
    )
    if is_bot:
        return None

    user = (
        _linked_user(login_account)
        or _linked_user(email_account)
        or _user_from_ladder(login_account, email_account)
        or _create_user(tenant, email=email, name=full_name)
    )

    evidence = {"email": email, "login": login, "source": source}
    link(login_account, user, method, evidence=evidence)
    link(email_account, user, method, evidence=evidence)
    UnresolvedIdentity.objects.filter(account__in=[login_account, email_account]).delete()
    return user


def _user_from_ladder(*accounts: Account) -> User | None:
    for account in accounts:
        for rung in LADDER:
            found = rung(account)
            if found is not None and not found.propose_only:
                return found.user
    return None


def _create_user(tenant: Tenant, *, email: str, name: str = "") -> User:
    # A Developer row too: facts still carry a Developer foreign key.
    developer = Developer.objects.create(tenant=tenant, display_name=name or email)
    return User.objects.create(tenant=tenant, primary_email=email, name=name, developer=developer)


def record_pairs(tenant: Tenant, pairs: Iterable, **kwargs) -> int:
    """Apply a batch of harvested pairs. Bots are stored but never become a person."""
    placed = 0
    for pair in pairs:
        user = record_pair(
            tenant,
            email=pair.email,
            login=pair.login,
            full_name=getattr(pair, "full_name", ""),
            api_type=getattr(pair, "api_type", ""),
            **kwargs,
        )
        if user is not None:
            placed += 1
    return placed
