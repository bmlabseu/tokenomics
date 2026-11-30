"""The identity spine must reach the table the OTLP writer reads.

Resolution creates Account/User/UserAccount. Enrichment queries
tenants.DeveloperIdentity. Without a projection between them the ladder places a
developer and their spend still lands in the unassigned bucket.
"""

from __future__ import annotations

import pytest

from identity import resolution, writeback
from identity.models import Account, Method
from otlp import enrich
from tenants.models import DeveloperIdentity

pytestmark = pytest.mark.django_db


def _event(tenant_id, email="dev@acme.example"):
    return {
        "tenant_id": str(tenant_id),
        "ts_nano": 1_786_966_349_000_000_000,
        "event_name": "claude_code.api_request",
        "attributes": {"model": "claude-opus-4-5-20250929", "user.email": email},
        "resource": {},
    }


@pytest.fixture
def tenant(make_tenant):
    return make_tenant("acme")


def _pair(tenant, email="dev@acme.example", login="devuser"):
    """Harvest a (git email, VCS login) pair -- the highest-ROI rung."""
    return resolution.record_pair(tenant, email=email, login=login, method=Method.VCS_COMMIT_PAIR)


def test_linking_projects_into_developer_identity(tenant):
    _pair(tenant)

    rows = DeveloperIdentity.objects.filter(tenant=tenant)
    assert rows.exists(), (
        "Resolution linked an account but wrote no DeveloperIdentity row, so the "
        "OTLP writer cannot see the developer at all."
    )


def test_a_resolved_developer_is_visible_to_the_writer(tenant):
    _pair(tenant)

    developer_id = enrich.enrich_event(_event(tenant.pk))["developer_id"]
    assert developer_id, "The ladder placed a developer the writer still cannot resolve"


def test_resolution_is_visible_immediately_not_after_the_ttl(tenant):
    """The negative cache must be busted by the projection, not waited out."""
    # Prime the miss, exactly as live traffic would before resolution runs.
    assert enrich.enrich_event(_event(tenant.pk))["developer_id"] == ""

    _pair(tenant)

    assert enrich.enrich_event(_event(tenant.pk))["developer_id"] != ""


def test_a_git_sourced_email_still_resolves_telemetry(tenant):
    """An email is an email; the kind records provenance, not a namespace."""
    _pair(tenant)
    DeveloperIdentity.objects.filter(tenant=tenant).update(kind=DeveloperIdentity.Kind.GIT_EMAIL)
    enrich.invalidate_developer(str(tenant.pk), "dev@acme.example")

    assert enrich.enrich_event(_event(tenant.pk))["developer_id"] != ""


def test_unlink_retracts_the_projection(tenant):
    _pair(tenant)
    assert enrich.enrich_event(_event(tenant.pk))["developer_id"] != ""

    for account in Account.objects.filter(tenant=tenant):
        resolution.unlink(account)

    assert enrich.enrich_event(_event(tenant.pk))["developer_id"] == "", (
        "An unlinked account still resolves, so a split leaves stale attribution."
    )


def test_projection_is_idempotent(tenant):
    _pair(tenant)
    before = DeveloperIdentity.objects.filter(tenant=tenant).count()

    _pair(tenant)

    assert DeveloperIdentity.objects.filter(tenant=tenant).count() == before


def test_sso_subject_accounts_are_skipped_not_crashed(tenant):
    """SSO_SUBJECT has no DeveloperIdentity counterpart yet."""
    account = Account.objects.create(
        tenant=tenant,
        domain_id="idp:Account:0:subject-1",
        kind=Account.Kind.SSO_SUBJECT,
        value="subject-1",
    )
    assert writeback.project(account, None) is None


def test_projection_does_not_leak_across_tenants(make_tenant):
    a, b = make_tenant("acme"), make_tenant("globex")
    _pair(a)

    assert enrich.enrich_event(_event(b.pk))["developer_id"] == ""
