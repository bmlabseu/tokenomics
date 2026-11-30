"""Digest suppression and budget firing, against a real ClickHouse.

Mocking ClickHouse gives false confidence about exactly the things that
break: AggregateFunction states and the *Merge functions the daily rollups
need. Follows the same throwaway-database harness as test_role_sweep.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import clickhouse_connect
import pytest
from django.conf import settings
from django.utils import timezone

from analytics import guard
from notifications import budgets, digest
from notifications.models import BudgetRule, NotificationTarget
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

T0 = datetime(2026, 8, 1, 10, 0)
DAY = T0.date()


@pytest.fixture
def store(ch, ch_conn, monkeypatch):
    """Point every reader that goes through analytics.guard / notifications
    at this test's throwaway database -- notifications.budgets imports
    TenantQuery from analytics.guard, so patching that module's client is
    enough for both the digest and the budget evaluator."""
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


def _seed(store, tenant_id: str) -> None:
    store.insert(
        "event_raw",
        [
            store.event(
                tenant_id,
                "s1",
                T0,
                cost=5_000_000,
                user_email="ada@acme.example",
                developer_id="dev-ada",
                team_id="platform",
            ),
            store.event(
                tenant_id,
                "s2",
                T0 + timedelta(minutes=5),
                cost=3_000_000,
                user_email="grace@acme.example",
                developer_id="dev-grace",
                team_id="platform",
            ),
        ],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, tenant_id)


def _flatten(store, tenant_id: str) -> None:
    """Raw events land in `event_raw`; the daily rollups the digest and the
    budget evaluator read are a *flattened* copy `analytics.tasks.rebuild`
    produces from `v_request_attributed` -- there is no materialized view
    wired directly to `event_raw` for these tables, so a test that only
    inserts and never rebuilds queries empty rollups forever."""
    from analytics.tasks import rebuild

    rebuild(
        store.client,
        tenant_id,
        DAY - timedelta(days=1),
        DAY + timedelta(days=1),
        database=store.database,
    )


def test_a_team_only_tenant_gets_no_developer_names_in_the_digest(store, make_tenant):
    """CLAUDE.md invariant 8: suppression happens in SQL, and the digest reads
    the same policy-scoped query layer the dashboard does -- it must not be a
    second path that quietly bypasses the floor."""
    from tenants.models import DataPolicy

    tenant = make_tenant(
        "acme-digest-team-only",
        reporting_granularity=DataPolicy.Granularity.TEAM_ONLY,
        min_group_size=5,
    )
    _seed(store, str(tenant.pk))

    content = digest.render_digest(tenant, today=DAY + timedelta(days=1))

    assert "ada@acme.example" not in content.body
    assert "grace@acme.example" not in content.body
    assert "Top developers" not in content.body
    # The organisation-level total still gets through -- team-only hides
    # *who*, never *how much*.
    assert "Total spend" in content.body


def test_an_individual_policy_tenant_gets_named_developers_in_the_digest(store, make_tenant):
    from tenants.models import DataPolicy

    tenant = make_tenant(
        "acme-digest-individual", reporting_granularity=DataPolicy.Granularity.INDIVIDUAL
    )
    _seed(store, str(tenant.pk))

    content = digest.render_digest(tenant, today=DAY + timedelta(days=1))

    assert "ada@acme.example" in content.body
    assert "Top developers" in content.body


def test_budget_spend_for_org_scope_sums_the_whole_tenant(store, make_tenant):
    tenant = make_tenant("acme-budget-org")
    _seed(store, str(tenant.pk))

    spend = budgets.spend_for(
        str(tenant.pk), BudgetRule.ScopeKind.ORG, "", BudgetRule.Window.MONTH, today=DAY
    )
    assert spend == 8_000_000


def test_budget_spend_for_a_developer_scope_isolates_one_person(store, make_tenant):
    tenant = make_tenant("acme-budget-dev")
    _seed(store, str(tenant.pk))

    spend = budgets.spend_for(
        str(tenant.pk),
        BudgetRule.ScopeKind.DEVELOPER,
        "dev-ada",
        BudgetRule.Window.MONTH,
        today=DAY,
    )
    assert spend == 5_000_000


def test_budget_spend_for_a_team_scope_sums_only_that_team(store, make_tenant):
    tenant = make_tenant("acme-budget-team")
    _seed(store, str(tenant.pk))
    store.insert(
        "event_raw",
        [
            store.event(
                str(tenant.pk),
                "s3",
                T0,
                cost=1_000_000,
                user_email="other@acme.example",
                developer_id="dev-other",
                team_id="research",
            )
        ],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, str(tenant.pk))

    spend = budgets.spend_for(
        str(tenant.pk), BudgetRule.ScopeKind.TEAM, "platform", BudgetRule.Window.MONTH, today=DAY
    )
    assert spend == 8_000_000


def test_a_budget_rule_fires_exactly_once_per_window(store, make_tenant):
    tenant = make_tenant("acme-budget-fire")
    _seed(store, str(tenant.pk))

    target = NotificationTarget.objects.create(
        tenant=tenant, kind=NotificationTarget.Kind.EMAIL, address="oncall@acme.example"
    )
    rule = BudgetRule.objects.create(
        tenant=tenant,
        scope_kind=BudgetRule.ScopeKind.ORG,
        window=BudgetRule.Window.MONTH,
        threshold_usd_micros=1_000_000,
        target=target,
    )

    due = budgets.due_rules(tenant, today=DAY)
    assert [r.pk for r, _ in due] == [rule.pk]

    from notifications import delivery

    delivery.mark_fired(rule)
    rule.refresh_from_db()
    # mark_fired stamps wall-clock now; every date in this test is pinned to
    # DAY (2026-08-01), so re-pin the stamp inside that window or the
    # next-month assertion below starts failing the moment the real calendar
    # passes September 2026.
    rule.last_fired_at = timezone.make_aware(T0 + timedelta(hours=1))
    rule.save(update_fields=["last_fired_at"])

    # Still inside the same month: must not fire again.
    assert budgets.due_rules(tenant, today=DAY) == []

    # A day in the *next* month is a new window: the firing guard resets even
    # though there is no spend seeded for it to compare against.
    next_month = DAY.replace(day=28) + timedelta(days=7)
    assert budgets.has_fired_this_window(rule, today=next_month) is False


def test_a_disabled_rule_never_fires(store, make_tenant):
    tenant = make_tenant("acme-budget-disabled")
    _seed(store, str(tenant.pk))
    target = NotificationTarget.objects.create(
        tenant=tenant, kind=NotificationTarget.Kind.EMAIL, address="oncall@acme.example"
    )
    BudgetRule.objects.create(
        tenant=tenant,
        scope_kind=BudgetRule.ScopeKind.ORG,
        window=BudgetRule.Window.MONTH,
        threshold_usd_micros=1_000_000,
        target=target,
        enabled=False,
    )
    assert budgets.due_rules(tenant, today=DAY) == []


def test_a_rule_under_threshold_does_not_fire(store, make_tenant):
    tenant = make_tenant("acme-budget-under")
    _seed(store, str(tenant.pk))
    target = NotificationTarget.objects.create(
        tenant=tenant, kind=NotificationTarget.Kind.EMAIL, address="oncall@acme.example"
    )
    BudgetRule.objects.create(
        tenant=tenant,
        scope_kind=BudgetRule.ScopeKind.ORG,
        window=BudgetRule.Window.MONTH,
        threshold_usd_micros=999_000_000,
        target=target,
    )
    assert budgets.due_rules(tenant, today=DAY) == []
