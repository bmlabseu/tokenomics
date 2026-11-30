"""GDPR erasure and export, against a real ClickHouse.

The claims under test are exactly the ones that cannot be trusted from
inspection: that erasure leaves no row in Postgres or ClickHouse for the
developer, that the cost those rows carried survives under
`__unallocated__` rather than vanishing (invariant 11), and that an export
never carries a byte of anyone else's data.
"""

from __future__ import annotations

from datetime import datetime

import clickhouse_connect
import pytest
from django.conf import settings

from accounts.models import Role
from analytics import guard
from ingest.models import Session as IngestSession
from ingest.models import SessionInterval
from tenants import erasure
from tenants.models import Developer, DeveloperIdentity
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

T0 = datetime(2026, 8, 5, 10, 0)

TOOL_DECISION_COLUMNS = [
    "tenant_id",
    "ts",
    "session_id",
    "user_email",
    "developer_id",
    "tool",
    "tool_name",
    "decision",
    "source",
    "team_id",
]


@pytest.fixture
def store(ch, ch_conn, monkeypatch):
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


@pytest.fixture
def owner(client, make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    client.force_login(user)
    return user


@pytest.fixture
def erasable_developer(store, tenant_a):
    """One developer with a fact row (cost-bearing), a tool-decision row
    (not cost-bearing), an identity spine, and Postgres session context."""
    developer = Developer.objects.create(tenant=tenant_a, display_name="Ada Lovelace")
    DeveloperIdentity.objects.create(
        tenant=tenant_a,
        developer=developer,
        kind=DeveloperIdentity.Kind.GIT_EMAIL,
        value="ada@acme.example",
    )
    developer_id = str(developer.pk)

    from identity.models import Account, Method, UserAccount
    from identity.models import User as IdentityUser

    identity_user = IdentityUser.objects.create(
        tenant=tenant_a, name="Ada Lovelace", primary_email="ada@acme.example", developer=developer
    )
    account = Account.objects.create(
        tenant=tenant_a,
        domain_id=f"email::{identity_user.pk}",
        kind=Account.Kind.EMAIL,
        value="ada@acme.example",
        email="ada@acme.example",
    )
    UserAccount.objects.create(
        account=account, user=identity_user, method=Method.EXACT_EMAIL, confidence=0.85
    )

    session = IngestSession.objects.create(
        tenant=tenant_a,
        session_id="s-erase",
        developer=developer,
        started_at=T0,
        last_seen_at=T0,
    )
    SessionInterval.objects.create(
        tenant=tenant_a,
        session=session,
        seq=0,
        repo_key="github.com/acme/app",
        branch="main",
        valid_from=T0,
    )

    store.insert(
        "event_raw",
        [store.event(str(tenant_a.pk), "s-erase", T0, cost=5_000_000, developer_id=developer_id)],
        harness.EVENT_COLUMNS,
    )
    store.insert(
        "fact_tool_decision",
        [
            [
                str(tenant_a.pk),
                T0,
                "s-erase",
                "ada@acme.example",
                developer_id,
                "claude_code",
                "Edit",
                "accept",
                "config",
                "platform",
            ]
        ],
        TOOL_DECISION_COLUMNS,
    )

    from analytics.tasks import rebuild

    rebuild(store.client, str(tenant_a.pk), T0.date(), T0.date(), database=store.database)
    return developer


def test_erasure_leaves_no_postgres_row_for_the_developer(store, tenant_a, erasable_developer):
    developer_id = erasable_developer.pk
    erasure.erase_developer(tenant_a, erasable_developer)

    assert not DeveloperIdentity.objects.filter(developer_id=developer_id).exists()
    assert not IngestSession.objects.filter(tenant=tenant_a, developer_id=developer_id).exists()

    from identity.models import Account
    from identity.models import User as IdentityUser

    assert not IdentityUser.objects.filter(developer_id=developer_id).exists()
    assert not Account.objects.filter(tenant=tenant_a, value="ada@acme.example").exists()

    erasable_developer.refresh_from_db()
    assert erasable_developer.display_name != "Ada Lovelace"
    assert erasable_developer.display_name.startswith("erased-")
    assert erasable_developer.excluded_from_reporting is True


def test_erasure_leaves_no_clickhouse_row_for_the_developer(store, tenant_a, erasable_developer):
    developer_id = str(erasable_developer.pk)
    erasure.erase_developer(tenant_a, erasable_developer)

    remaining = store.rows(
        f"SELECT count() AS n FROM {store.database}.fact_tool_decision "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND developer_id = {developer_id:String}",
        tenant_id=str(tenant_a.pk),
        developer_id=developer_id,
    )
    assert remaining[0]["n"] == 0

    remaining_facts = store.rows(
        f"SELECT count() AS n FROM {store.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND developer_id = {developer_id:String}",
        tenant_id=str(tenant_a.pk),
        developer_id=developer_id,
    )
    assert remaining_facts[0]["n"] == 0


def test_erasure_keeps_the_cost_under_unallocated(store, tenant_a, erasable_developer):
    """Invariant 11: the money the organisation was charged does not vanish
    just because the person who spent it was erased."""
    from attribution.buckets import UNALLOCATED

    result = erasure.erase_developer(tenant_a, erasable_developer)
    assert "fact_api_request" in result.clickhouse_tables_reassigned

    unallocated_cost = store.rows(
        f"SELECT sum(cost_usd_derived_micros) AS total FROM {store.database}.fact_api_request "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND developer_id = {developer_id:String}",
        tenant_id=str(tenant_a.pk),
        developer_id=UNALLOCATED,
    )
    assert unallocated_cost[0]["total"] == 5_000_000


def test_erasure_deletes_non_cost_tables_outright(store, tenant_a, erasable_developer):
    result = erasure.erase_developer(tenant_a, erasable_developer)
    assert "fact_tool_decision" in result.clickhouse_tables_deleted


def test_erasure_rebuilds_the_rollups_for_the_affected_day(store, tenant_a, erasable_developer):
    developer_id = str(erasable_developer.pk)
    erasure.erase_developer(tenant_a, erasable_developer)

    # The developer's own rollup row is gone...
    dev_rows = store.rows(
        f"SELECT countMerge(requests) AS n FROM {store.database}.agg_developer_daily "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND developer_id = {developer_id:String} "
        "GROUP BY developer_id",
        tenant_id=str(tenant_a.pk),
        developer_id=developer_id,
    )
    assert dev_rows == []

    # ...and the cost reappears under the unallocated bucket in the rebuilt
    # rollup, not just in the raw fact table.
    from attribution.buckets import UNALLOCATED

    unallocated_rows = store.rows(
        f"SELECT sumMerge(cost_usd_derived_micros) AS total "  # noqa: S608
        f"FROM {store.database}.agg_developer_daily "
        "WHERE tenant_id = {tenant_id:String} AND developer_id = {developer_id:String} "
        "GROUP BY developer_id",
        tenant_id=str(tenant_a.pk),
        developer_id=UNALLOCATED,
    )
    assert unallocated_rows and unallocated_rows[0]["total"] == 5_000_000


def test_erasure_is_audited_and_owner_gated(client, store, tenant_a, erasable_developer, owner):
    from audit.models import AuditEvent

    response = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/settings/developers/{erasable_developer.pk}/erase"
    )
    assert response.status_code == 200
    assert response.json()["tombstone"].startswith("erased-")
    assert AuditEvent.objects.filter(tenant=tenant_a, action="developer.erased").exists()


def test_an_admin_cannot_erase_only_an_owner_can(
    client, store, tenant_a, erasable_developer, make_user, make_member
):
    admin = make_user("admin@acme.example")
    make_member(admin, tenant_a, Role.ADMIN)
    client.force_login(admin)

    response = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/settings/developers/{erasable_developer.pk}/erase"
    )
    assert response.status_code == 403
    assert Developer.objects.filter(pk=erasable_developer.pk, display_name="Ada Lovelace").exists()


# -- export -------------------------------------------------------------------


def test_an_owner_can_export_any_developer(client, store, tenant_a, erasable_developer, owner):
    response = client.get(
        f"/api/v1/orgs/{tenant_a.slug}/settings/developers/{erasable_developer.pk}/export"
    )
    assert response.status_code == 200
    body = b"".join(response.streaming_content)
    import json

    payload = json.loads(body)
    assert payload["developer_id"] == erasable_developer.pk
    assert payload["usage_summary"]["cost"]["value"] == 5_000_000
    assert payload["sessions"][0]["session_id"] == "s-erase"


def test_self_export_contains_only_the_callers_data(
    client, store, tenant_a, erasable_developer, make_user, make_member
):
    """The self-export endpoint must never leak a colleague's data, even
    when other developers have measured spend in the same window."""
    other = Developer.objects.create(tenant=tenant_a, display_name="Grace Hopper")
    store.insert(
        "event_raw",
        [
            store.event(
                str(tenant_a.pk),
                "s-other",
                T0,
                cost=9_000_000,
                developer_id=str(other.pk),
                user_email="grace@acme.example",
            )
        ],
        harness.EVENT_COLUMNS,
    )
    from analytics.tasks import rebuild

    rebuild(store.client, str(tenant_a.pk), T0.date(), T0.date(), database=store.database)

    user = make_user("ada-login@acme.example")
    membership = make_member(user, tenant_a, Role.MEMBER)
    user.developer = erasable_developer
    user.save(update_fields=["developer"])
    client.force_login(user)

    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/me/export")
    assert response.status_code == 200
    import json

    payload = json.loads(b"".join(response.streaming_content))
    assert payload["developer_id"] == erasable_developer.pk
    assert payload["usage_summary"]["cost"]["value"] == 5_000_000
    assert "grace@acme.example" not in json.dumps(payload)
    assert len(payload["sessions"]) == 1
    assert payload["sessions"][0]["session_id"] == "s-erase"

    del membership  # fixture side effect only; not asserted on directly


def test_a_member_with_no_resolved_developer_gets_404_on_self_export(
    client, tenant_a, make_user, make_member
):
    user = make_user("unresolved@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    client.force_login(user)

    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/me/export")
    assert response.status_code == 404
