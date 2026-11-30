"""Mirroring the identity spine into ClickHouse, and sweeping the ladder.

Postgres stays the source of truth. These tables exist only so a fact can be
joined to a person and to the team that person was on at the time.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from analytics.ch import write_client
from identity.models import UNASSIGNED, Account, TeamUser, UserAccount
from identity.resolution import resolve_pending
from tenants.models import Tenant

logger = logging.getLogger(__name__)

BATCH = 5_000

# Open enrollment, stored rather than NULL so a range join needs no COALESCE.
OPEN_ENROLLMENT_END = datetime(2106, 1, 1, tzinfo=UTC)

ACCOUNT_COLUMNS = [
    "tenant_id",
    "account_domain_id",
    "kind",
    "value",
    "user_id",
    "is_bot",
    "method",
    "confidence",
    "updated_at",
]

ENROLLMENT_COLUMNS = [
    "tenant_id",
    "user_id",
    "team_id",
    "valid_from",
    "valid_to",
    "updated_at",
]


@shared_task(name="identity.tasks.resolve_tenant")
def resolve_tenant(tenant_id: int) -> int:
    return resolve_pending(Tenant.objects.get(pk=tenant_id))


@shared_task(name="identity.tasks.mirror_accounts")
def mirror_accounts(ch=None, database: str | None = None) -> int:
    # See ingest.tasks._insert's comment: a literal "tokenomics" default here once
    # silently coincided with settings and stops coinciding the moment a
    # deployment configures a different CLICKHOUSE_DATABASE.
    database = database or settings.CLICKHOUSE_DATABASE
    now = timezone.now()
    links = {
        row.account_id: row
        for row in UserAccount.objects.all().only("account_id", "user_id", "method", "confidence")
    }

    rows = []
    for account in Account.objects.order_by("pk").iterator(chunk_size=BATCH):
        link = links.get(account.pk)
        rows.append(
            [
                str(account.tenant_id),
                account.domain_id,
                account.kind,
                account.value,
                # An unresolved account still counts in org totals; it lands in
                # the unassigned bucket rather than disappearing.
                str(link.user_id) if link else UNASSIGNED,
                account.is_bot,
                link.method if link else "",
                link.confidence if link else 0.0,
                now,
            ]
        )
    return _insert(ch, database, "identity_account", ACCOUNT_COLUMNS, rows)


@shared_task(name="identity.tasks.mirror_enrollments")
def mirror_enrollments(ch=None, database: str | None = None) -> int:
    database = database or settings.CLICKHOUSE_DATABASE
    now = timezone.now()
    rows = [
        [
            str(enrollment.user.tenant_id),
            str(enrollment.user_id),
            enrollment.team.external_id,
            enrollment.valid_from,
            enrollment.valid_to or OPEN_ENROLLMENT_END,
            now,
        ]
        for enrollment in TeamUser.objects.select_related("team", "user")
        .order_by("pk")
        .iterator(chunk_size=BATCH)
    ]
    return _insert(ch, database, "team_enrollment", ENROLLMENT_COLUMNS, rows)


def _insert(ch, database: str, table: str, columns: list[str], rows: list[list]) -> int:
    if not rows:
        return 0
    ch = ch or write_client(database=database)
    for start in range(0, len(rows), BATCH):
        ch.insert(table, rows[start : start + BATCH], column_names=columns, database=database)
    return len(rows)


@shared_task(name="identity.tasks.resolve_all_tenants")
def resolve_all_tenants() -> int:
    """Fan resolution out across tenants; resolve_tenant takes a single id."""
    from tenants.models import Tenant

    queued = 0
    for tenant_id in Tenant.objects.values_list("pk", flat=True).iterator():
        resolve_tenant.delay(tenant_id)
        queued += 1
    return queued


@shared_task(name="identity.tasks.link_login_users")
def link_login_users() -> int:
    """Wire login accounts to measured developers by email.

    The GDPR self-access carve-out needs an `accounts.User` -> `Developer`
    edge. `DeveloperIdentity` is the table the OTLP writer already reads to
    resolve a telemetry identity to a developer, so the login side is linked
    by the same join key the writer trusts: a case-insensitive email match
    inside the same tenant. A login never *creates* the link to a different
    tenant's developer -- the tenant filter is load-bearing, not an
    optimisation, because it would be a cross-tenant person merge otherwise.

    Only unlinked users are touched, so re-running is idempotent and an admin's
    manual correction is never overwritten.
    """
    from accounts.models import User as LoginUser
    from tenants.models import DeveloperIdentity

    linked = 0
    identities = {
        (tenant_id, value.lower()): developer_id
        for tenant_id, value, developer_id in DeveloperIdentity.objects.filter(
            kind__in=[DeveloperIdentity.Kind.ANTHROPIC_EMAIL, DeveloperIdentity.Kind.GIT_EMAIL]
        ).values_list("tenant_id", "value", "developer_id")
    }
    if not identities:
        return 0

    for login in LoginUser.objects.filter(developer__isnull=True).only("pk", "email"):
        for membership in login.memberships.only("tenant_id"):
            developer_id = identities.get((membership.tenant_id, login.email.lower()))
            if developer_id is None:
                continue
            LoginUser.objects.filter(pk=login.pk).update(developer_id=developer_id)
            linked += 1
            break
    logger.info("Linked %d login users to developers", linked)
    return linked
