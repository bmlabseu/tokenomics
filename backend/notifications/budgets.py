"""Budget rule evaluation: how much a scope spent in its current window.

Reads the same daily rollups the dashboards read, through `TenantQuery` --
never a second, unscoped path to ClickHouse.
"""

from __future__ import annotations

from datetime import date, timedelta

from analytics.guard import TenantQuery
from notifications.models import BudgetRule

# One query per scope kind, each pre-aggregated to a single total row so the
# caller never has to know which rollup table backs which scope -- adding a
# fifth scope kind later is one more entry here, not a change to the caller.
_SCOPE_SQL: dict[str, str] = {
    BudgetRule.ScopeKind.ORG: """
        SELECT sumMerge(cost_usd_derived_micros) AS cost
        FROM agg_developer_daily
        WHERE tenant_id = {tenant_id:String} AND day BETWEEN {start:Date} AND {end:Date}
    """,
    BudgetRule.ScopeKind.TEAM: """
        SELECT sumMerge(cost_usd_derived_micros) AS cost
        FROM agg_team_daily
        WHERE tenant_id = {tenant_id:String} AND day BETWEEN {start:Date} AND {end:Date}
          AND team_id = {scope_key:String}
    """,
    BudgetRule.ScopeKind.REPO: """
        SELECT sumMerge(cost_usd_derived_micros) AS cost
        FROM agg_repo_daily
        WHERE tenant_id = {tenant_id:String} AND day BETWEEN {start:Date} AND {end:Date}
          AND repo_key = {scope_key:String}
    """,
    BudgetRule.ScopeKind.DEVELOPER: """
        SELECT sumMerge(cost_usd_derived_micros) AS cost
        FROM agg_developer_daily
        WHERE tenant_id = {tenant_id:String} AND day BETWEEN {start:Date} AND {end:Date}
          AND developer_id = {scope_key:String}
    """,
}


def window_bounds(window: str, *, today: date | None = None) -> tuple[date, date]:
    """The calendar window a rule's `window` field names, inclusive both ends."""
    today = today or date.today()
    if window == BudgetRule.Window.DAY:
        return today, today
    if window == BudgetRule.Window.WEEK:
        return today - timedelta(days=today.weekday()), today
    if window == BudgetRule.Window.MONTH:
        return today.replace(day=1), today
    raise ValueError(f"unknown budget window {window!r}")


def spend_for(
    tenant_id: str, scope_kind: str, scope_key: str, window: str, *, today: date | None = None
) -> int:
    """This scope's derived cost, summed over its current window so far."""
    start, end = window_bounds(window, today=today)
    sql = _SCOPE_SQL[scope_kind]
    params: dict = {"start": start, "end": end}
    if scope_kind != BudgetRule.ScopeKind.ORG:
        params["scope_key"] = scope_key
    rows = TenantQuery(tenant_id).run(sql, params)
    if not rows:
        return 0
    return rows[0].get("cost") or 0


def has_fired_this_window(rule: BudgetRule, *, today: date | None = None) -> bool:
    """Whether the rule already fired inside the window currently in force.

    Compares against the window's *start*, not "within the last N hours" --
    an hourly evaluator that instead checked "fired in the last 24h" would
    refire every day of a week-long window, and one that checked "ever fired"
    would never refire once a threshold was crossed once, in a later month.
    """
    if rule.last_fired_at is None:
        return False
    start, _ = window_bounds(rule.window, today=today)
    return rule.last_fired_at.date() >= start


def due_rules(tenant, *, today: date | None = None) -> list[tuple[BudgetRule, int]]:
    """Enabled rules whose current-window spend has crossed the threshold and
    have not already fired for that window. Returns (rule, spend_micros) pairs."""
    due = []
    for rule in BudgetRule.objects.filter(tenant=tenant, enabled=True).select_related("target"):
        if has_fired_this_window(rule, today=today):
            continue
        spend = spend_for(str(tenant.pk), rule.scope_kind, rule.scope_key, rule.window, today=today)
        if spend >= rule.threshold_usd_micros:
            due.append((rule, spend))
    return due
