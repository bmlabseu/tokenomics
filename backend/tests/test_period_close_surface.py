"""Surface tests for monthly close: the guard, the beat task, the command and
the three endpoints.

`attribution.periods` itself (`close_period`, `restate`, `ledger_total_micros`)
is proven against real facts in `test_attribution_periods.py` and is out of
scope here -- this file is everything that *calls* it, so every view test
monkeypatches `attribution.close.periods.read_snapshot` to return a fixed
snapshot rather than needing ClickHouse, the same pattern
`test_session_panel_view.py` uses for `analytics.sessions.session_panel`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from accounts.models import Role
from attribution import close as close_module
from attribution.models import GRADE_CONFIDENCE, AttributionRuleSet, ClosedPeriod, Grade
from attribution.periods import Correction, SnapshotRow, restate
from attribution.tasks import close_previous_period
from ingest.models import Session as IngestSession
from ingest.models import SessionInterval

pytestmark = pytest.mark.django_db

PERIOD = datetime(2026, 3, 1, tzinfo=UTC).date()


def _rows(cost=1_000_000):
    return [
        SnapshotRow("", "github.com/acme/app", 42, "dev-1", "platform", 10, cost, 100, 50, 0, 0),
        SnapshotRow("__unallocated__", "", 0, "dev-2", "platform", 4, 250_000, 40, 20, 0, 0),
    ]


@pytest.fixture(autouse=True)
def _stub_snapshot(monkeypatch):
    """No ClickHouse needed: every check()/close() reads this fixed snapshot."""
    monkeypatch.setattr(
        close_module.periods, "read_snapshot", lambda ch, tenant_id, period, database=None: _rows()
    )


def _open_interval(tenant, *, valid_from) -> SessionInterval:
    session = IngestSession.objects.create(
        tenant=tenant,
        session_id=f"sess-{valid_from.isoformat()}",
        started_at=valid_from,
        last_seen_at=valid_from,
    )
    return SessionInterval.objects.create(
        tenant=tenant,
        session=session,
        seq=0,
        repo_key="github.com/acme/app",
        branch="main",
        valid_from=valid_from,
        valid_to=None,
    )


# ---------------------------------------------------------------------------
# 1. The guard
# ---------------------------------------------------------------------------


def test_check_reports_open_intervals_and_close_refuses_without_force(tenant_a):
    _open_interval(tenant_a, valid_from=datetime(2026, 3, 6, tzinfo=UTC))

    result = close_module.check(tenant_a, PERIOD)
    assert result.open_intervals == 1
    assert result.late_sessions == 0
    assert result.already_closed is False
    assert result.ledger_preview_micros == 1_250_000

    with pytest.raises(close_module.CloseRefused) as excinfo:
        close_module.close(tenant_a, PERIOD)
    assert excinfo.value.check.open_intervals == 1

    closed = close_module.close(tenant_a, PERIOD, force=True)
    assert closed.row_count == 2
    assert ClosedPeriod.objects.filter(tenant=tenant_a, period=PERIOD).exists()


# ---------------------------------------------------------------------------
# 2. Beat task
# ---------------------------------------------------------------------------


def test_beat_task_closes_ready_tenants_and_logs_a_refusal_without_raising(make_tenant, caplog):
    ready_1 = make_tenant("ready-one")
    ready_2 = make_tenant("ready-two")
    blocked = make_tenant("blocked")

    period = close_module.previous_period(timezone.now().date())
    _open_interval(blocked, valid_from=datetime.combine(period, datetime.min.time(), tzinfo=UTC))

    with caplog.at_level("WARNING", logger="attribution.tasks"):
        result = close_previous_period()

    assert result == {"closed": 2, "refused": 1}
    assert ClosedPeriod.objects.filter(tenant=ready_1, period=period).exists()
    assert ClosedPeriod.objects.filter(tenant=ready_2, period=period).exists()
    assert not ClosedPeriod.objects.filter(tenant=blocked, period=period).exists()
    assert any("Monthly close refused" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# 3. Management command
# ---------------------------------------------------------------------------


def test_dry_run_command_reports_and_writes_nothing(tenant_a):
    out = StringIO()
    call_command(
        "close_period", "--tenant", tenant_a.slug, "--period", "2026-03", "--dry-run", stdout=out
    )

    assert "ledger_preview" in out.getvalue()
    assert ClosedPeriod.objects.count() == 0


# ---------------------------------------------------------------------------
# 4. GET periods
# ---------------------------------------------------------------------------


def test_get_periods_lists_a_closed_period_with_restatement_reflected(
    client, tenant_a, make_user, make_member
):
    closed = close_module.close(tenant_a, PERIOD)
    restate(
        tenant_a,
        PERIOD,
        [Correction(from_micros=1_000_000, to_micros=1_100_000)],
        reason="undercounted a batch",
    )

    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    client.force_login(user)

    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/periods")
    assert response.status_code == 200
    body = response.json()

    assert len(body["periods"]) == 1
    row = body["periods"][0]
    assert row["period"] == "2026-03"
    assert row["cost_usd_derived_micros"]["value"] == closed.cost_usd_derived_micros
    # 1,250,000 signed + (-1,000,000 reversal) + 1,100,000 re-entry.
    assert row["ledger_total_micros"]["value"] == 1_350_000
    assert row["restatements"] == 2
    assert "next_closable" in body


# ---------------------------------------------------------------------------
# 5. POST close
# ---------------------------------------------------------------------------


def test_post_close_role_gate_dry_run_real_close_then_conflict(
    client, tenant_a, make_user, make_member
):
    admin = make_user("admin@acme.example")
    make_member(admin, tenant_a, Role.ADMIN)
    client.force_login(admin)
    forbidden = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/periods/2026-03/close", {}, content_type="application/json"
    )
    assert forbidden.status_code == 403

    owner = make_user("owner@acme.example")
    make_member(owner, tenant_a, Role.OWNER)
    client.force_login(owner)

    dry_run = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/periods/2026-03/close",
        {"dry_run": True},
        content_type="application/json",
    )
    assert dry_run.status_code == 200
    assert dry_run.json()["already_closed"] is False
    assert ClosedPeriod.objects.count() == 0

    real = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/periods/2026-03/close",
        {},
        content_type="application/json",
    )
    assert real.status_code == 201
    assert real.json()["period"] == "2026-03"
    assert ClosedPeriod.objects.filter(tenant=tenant_a, period=PERIOD).exists()

    second = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/periods/2026-03/close",
        {},
        content_type="application/json",
    )
    assert second.status_code == 409


# ---------------------------------------------------------------------------
# 6. GET attribution/rules
# ---------------------------------------------------------------------------


def test_get_attribution_rules_matches_grade_confidence(client, tenant_a, make_user, make_member):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    client.force_login(user)

    ruleset = AttributionRuleSet.effective(tenant_a)
    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/attribution/rules")
    assert response.status_code == 200
    body = response.json()

    assert body["version"] == ruleset.version
    rules = body["rules"]
    assert len(rules) == len(ruleset.ordered_rules())
    for row, rule in zip(rules, ruleset.ordered_rules(), strict=True):
        assert row["position"] == rule.position
        assert row["grade"] == rule.grade
        assert row["confidence"] == GRADE_CONFIDENCE[Grade(rule.grade)]


# ---------------------------------------------------------------------------
# 7. Foreign tenant
# ---------------------------------------------------------------------------


def test_foreign_tenant_gets_404_including_on_post_close(client, user_b, tenant_a):
    client.force_login(user_b)

    assert client.get(f"/api/v1/orgs/{tenant_a.slug}/periods").status_code == 404
    assert client.get(f"/api/v1/orgs/{tenant_a.slug}/attribution/rules").status_code == 404

    response = client.post(
        f"/api/v1/orgs/{tenant_a.slug}/periods/2026-03/close",
        {},
        content_type="application/json",
    )
    assert response.status_code == 404
