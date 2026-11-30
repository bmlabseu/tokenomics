"""The identity mirror, against a real ClickHouse.

The claim under test is the one a mirror can silently get wrong: a fact from
February must resolve to February's team, not to the team the person is on now.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from identity import teams
from identity.models import Account, Method, User
from identity.resolution import ensure_account, link
from identity.tasks import mirror_accounts, mirror_enrollments
from tenants.models import Team
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch


def dt(month: int, day: int = 1) -> datetime:
    return datetime(2026, month, day, tzinfo=UTC)


@pytest.fixture
def spine(make_tenant):
    tenant = make_tenant("acme")
    user = User.objects.create(tenant=tenant, primary_email="victor@acme.example")
    platform = Team.objects.create(tenant=tenant, external_id="platform", name="Platform")
    payments = Team.objects.create(tenant=tenant, external_id="payments", name="Payments")

    account = ensure_account(tenant, kind=Account.Kind.EMAIL, value="victor@acme.example")
    link(account, user, Method.VCS_COMMIT_PAIR)
    ensure_account(tenant, kind=Account.Kind.EMAIL, value="stranger@nowhere.example")

    teams.enroll(user, platform, valid_from=dt(1))
    teams.enroll(user, payments, valid_from=dt(3))
    return tenant, user


def test_an_unresolved_account_mirrors_as_unassigned(ch, spine):
    tenant, _ = spine
    mirror_accounts(ch=ch.client, database=ch.database)

    rows = ch.rows(
        f"SELECT value, user_id, method FROM {ch.database}.v_identity_account "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} ORDER BY value",
        tenant_id=str(tenant.pk),
    )

    assert [row["value"] for row in rows] == ["stranger@nowhere.example", "victor@acme.example"]
    assert rows[0]["user_id"] == "__unassigned__"
    assert rows[1]["method"] == Method.VCS_COMMIT_PAIR


def test_february_resolves_to_februarys_team_in_the_range_join(ch, spine):
    tenant, user = spine
    mirror_enrollments(ch=ch.client, database=ch.database)

    sql = (
        f"SELECT team_id FROM {ch.database}.v_team_enrollment "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String} AND user_id = {user_id:String} "
        "AND {ts:DateTime64(3)} >= valid_from AND {ts:DateTime64(3)} < valid_to"
    )
    params = {"tenant_id": str(tenant.pk), "user_id": str(user.pk)}

    february = ch.rows(sql, ts=dt(2, 14), **params)
    march = ch.rows(sql, ts=dt(3, 14), **params)

    assert [row["team_id"] for row in february] == ["platform"]
    assert [row["team_id"] for row in march] == ["payments"]


def test_remirroring_replaces_rather_than_duplicates(ch, spine):
    tenant, _ = spine
    mirror_accounts(ch=ch.client, database=ch.database)
    mirror_accounts(ch=ch.client, database=ch.database)

    rows = ch.rows(
        f"SELECT count() AS n FROM {ch.database}.v_identity_account "  # noqa: S608
        "WHERE tenant_id = {tenant_id:String}",
        tenant_id=str(tenant.pk),
    )

    assert rows[0]["n"] == 2
