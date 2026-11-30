"""The reconciliation smoke exists because a broken rollup chain is silent.

The whole thing is a sum-comparison: what the facts add up to against what the
rollups say. These tests pin both outcomes without a live server by stubbing
the chokepoint, so a future change that makes the smoke always-pass (compare
wrong columns, hardcode a table) fails loudly instead of shipping a no-op
alarm.
"""

from __future__ import annotations

import pytest

from analytics import guard as guard_module
from analytics.management.commands.reconcile_smoke import Command

pytestmark = pytest.mark.django_db

_original_assert_scoped = guard_module.TenantQuery._assert_scoped


def _stub_runner(monkeypatch, sums: dict[str, int]):
    class FakeQuery:
        def __init__(self, tenant_id):
            self.tenant_id = tenant_id

        def run(self, sql, params):
            _original_assert_scoped(sql)
            if "agg_developer_daily" in sql:
                return [{"sumMerge(cost_usd_derived_micros)": sums["rollup"]}]
            if "fact_api_request" in sql:
                return [{"sum(cost_usd_derived_micros)": sums["fact"]}]
            raise AssertionError(f"unexpected sql in smoke: {sql[:60]}")

    monkeypatch.setattr(guard_module, "TenantQuery", FakeQuery)


def test_smoke_passes_when_facts_and_rollups_agree(make_tenant, monkeypatch):
    make_tenant("acme")
    _stub_runner(monkeypatch, {"rollup": 1000, "fact": 1000})

    cmd = Command()
    assert cmd._check_day(__import__("datetime").date(2026, 3, 1)) == []


def test_smoke_fails_when_a_rollup_drifts(make_tenant, monkeypatch):
    make_tenant("acme")
    _stub_runner(monkeypatch, {"rollup": 900, "fact": 1000})

    cmd = Command()
    drift = cmd._check_day(__import__("datetime").date(2026, 3, 1))
    assert drift, "drift must be reported, not silently accepted"
    _tenant, table, fact, rollup = drift[0]
    assert table == "agg_developer_daily"
    assert (fact, rollup) == ("1000", "900")


def test_smoke_detects_zero_facts_against_nonzero_rollup(make_tenant, monkeypatch):
    make_tenant("acme")
    # The classic broken-chain shape: query returns no fact rows (missing data)
    # while a stale rollup still holds yesterday's number.
    _stub_runner(monkeypatch, {"rollup": 500, "fact": 0})

    cmd = Command()
    assert cmd._check_day(__import__("datetime").date(2026, 3, 1))
