"""Recommendation detectors, against a real ClickHouse.

Mocking ClickHouse gives false confidence about exactly the things that break
here: `AggregateFunction` states, the trailing-mean window function, and the
ASOF join `v_request_attributed` performs before `agg_repo_developer_daily`
ever sees a `repo_key`. Follows the same throwaway-database harness as
`test_notifications_clickhouse.py`.

Every test in this file also stands as a grain check: CLAUDE.md's invariant 8
requires these detectors to work at org/team/repo/model/seat grain only, and
`test_no_detector_ever_names_a_developer` asserts that directly across all six.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import clickhouse_connect
import pytest
from django.conf import settings

from analytics import guard
from analytics.queries import Window
from analytics.tasks import rebuild
from pricing.models import ModelPrice, TokenType, UnpricedModel
from recommendations import detectors
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

T0 = datetime(2026, 6, 1, 10, 0)
REPO = "github.com/acme/app"


@pytest.fixture
def store(ch, ch_conn, monkeypatch):
    """Point `TenantQuery` at this test's throwaway database."""
    monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
    monkeypatch.setattr(
        guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
    )
    yield ch
    guard._client = None


def _flatten(store, tenant_id: str, start: date, end: date) -> None:
    rebuild(store.client, tenant_id, start, end, database=store.database)


def _price(model: str, token_type: str, micros_per_million: int, provider: str = "anthropic"):
    ModelPrice.objects.create(
        provider=provider,
        model=model,
        token_type=token_type,
        usd_micros_per_million_tokens=micros_per_million,
        valid_from=date(2020, 1, 1),
        source="test fixture",
    )


# ---------------------------------------------------------------------------
# unpriced_models
# ---------------------------------------------------------------------------


def test_unpriced_models_only_flags_a_model_this_tenant_has_observed(store, make_tenant):
    tenant = make_tenant("acme-unpriced")
    tenant_id = str(tenant.pk)
    day = T0.date()

    store.insert(
        "event_raw",
        [store.event(tenant_id, "s1", T0, model="mystery-model-9000", team_id="platform")],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, tenant_id, day, day)

    UnpricedModel.objects.create(provider="anthropic", model="mystery-model-9000")
    UnpricedModel.objects.create(provider="anthropic", model="never-seen-by-this-tenant")

    window = Window(tenant_id=tenant_id, start=day, end=day)
    candidates = detectors.detect_unpriced_models(tenant_id, window)

    assert [c.subject_key for c in candidates] == ["mystery-model-9000"]
    assert candidates[0].subject_kind == "model"
    assert candidates[0].estimated_savings_micros == 0


# ---------------------------------------------------------------------------
# cache_bloat
# ---------------------------------------------------------------------------


def test_cache_bloat_flags_a_team_with_wasteful_cache_creation(store, make_tenant):
    tenant = make_tenant("acme-cache-bloat")
    tenant_id = str(tenant.pk)
    day = T0.date()
    _price("claude-sonnet-4-5", TokenType.CACHE_CREATION, 3_750_000)

    store.insert(
        "event_raw",
        [
            store.event(
                tenant_id,
                "s1",
                T0,
                model="claude-sonnet-4-5",
                team_id="platform",
                cost=2_000_000,
                attributes={"cache_read_tokens": "50000", "cache_creation_tokens": "100000"},
            )
        ],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, tenant_id, day, day)

    window = Window(tenant_id=tenant_id, start=day, end=day)
    candidates = detectors.detect_cache_bloat(tenant_id, window)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.subject_kind == "team"
    assert candidate.subject_key == "platform"
    # creation_cost = 100_000 tokens * 3.75/MTok = 375_000 micros;
    # savings = 375_000 * 0.5 coefficient.
    assert candidate.estimated_savings_micros == 187_500


def test_cache_bloat_does_not_flag_a_team_whose_reads_dominate(store, make_tenant):
    tenant = make_tenant("acme-cache-healthy")
    tenant_id = str(tenant.pk)
    day = T0.date()
    _price("claude-sonnet-4-5", TokenType.CACHE_CREATION, 3_750_000)

    store.insert(
        "event_raw",
        [
            store.event(
                tenant_id,
                "s1",
                T0,
                model="claude-sonnet-4-5",
                team_id="platform",
                cost=2_000_000,
                # cache_read >= 2x cache_creation: reads dominate, no bloat.
                attributes={"cache_read_tokens": "500000", "cache_creation_tokens": "100000"},
            )
        ],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, tenant_id, day, day)

    window = Window(tenant_id=tenant_id, start=day, end=day)
    assert detectors.detect_cache_bloat(tenant_id, window) == []


def test_cache_bloat_remeasure_returns_none_once_the_team_vanishes(store, make_tenant):
    tenant = make_tenant("acme-cache-vanish")
    tenant_id = str(tenant.pk)
    day = T0.date()

    # No rows for this team in the measured window at all.
    later = day + timedelta(days=10)
    value = detectors._remeasure_cache_bloat(tenant_id, "platform", day, later)
    assert value is None


# ---------------------------------------------------------------------------
# cost_outlier
# ---------------------------------------------------------------------------


def test_cost_outlier_flags_a_repo_day_far_above_its_trailing_mean(store, make_tenant):
    tenant = make_tenant("acme-outlier")
    tenant_id = str(tenant.pk)
    start_day = T0.date()

    events = []
    intervals = []
    for offset in range(10):
        day_ts = T0 + timedelta(days=offset)
        session = f"s{offset}"
        intervals.append([tenant_id, session, 0, REPO, "main", day_ts, day_ts + timedelta(hours=1)])
        # Baseline cost, then a spike on the last day.
        cost = 10_000_000 if offset == 9 else 100_000
        events.append(store.event(tenant_id, session, day_ts + timedelta(minutes=5), cost=cost))

    store.insert("session_interval", intervals, harness.INTERVAL_COLUMNS)
    store.insert("event_raw", events, harness.EVENT_COLUMNS)

    end_day = start_day + timedelta(days=9)
    _flatten(store, tenant_id, start_day, end_day)

    window = Window(tenant_id=tenant_id, start=end_day, end=end_day)
    candidates = detectors.detect_cost_outlier(tenant_id, window)

    assert len(candidates) == 1
    assert candidates[0].subject_kind == "repo"
    assert candidates[0].subject_key == REPO
    assert candidates[0].window_start == end_day
    # informational: no savings sized for a measured spike.
    assert candidates[0].estimated_savings_micros == 0


def test_cost_outlier_is_silent_when_spend_is_flat(store, make_tenant):
    tenant = make_tenant("acme-outlier-flat")
    tenant_id = str(tenant.pk)
    start_day = T0.date()

    events = []
    intervals = []
    for offset in range(10):
        day_ts = T0 + timedelta(days=offset)
        session = f"s{offset}"
        intervals.append([tenant_id, session, 0, REPO, "main", day_ts, day_ts + timedelta(hours=1)])
        events.append(store.event(tenant_id, session, day_ts + timedelta(minutes=5), cost=100_000))

    store.insert("session_interval", intervals, harness.INTERVAL_COLUMNS)
    store.insert("event_raw", events, harness.EVENT_COLUMNS)

    end_day = start_day + timedelta(days=9)
    _flatten(store, tenant_id, start_day, end_day)

    window = Window(tenant_id=tenant_id, start=end_day, end=end_day)
    assert detectors.detect_cost_outlier(tenant_id, window) == []


# ---------------------------------------------------------------------------
# model_mix
# ---------------------------------------------------------------------------


def test_model_mix_flags_trivial_tool_free_sessions_on_the_priciest_model(store, make_tenant):
    tenant = make_tenant("acme-model-mix")
    tenant_id = str(tenant.pk)
    day = T0.date()

    _price("claude-opus-4-5", TokenType.OUTPUT, 75_000_000)
    _price("claude-haiku-4-5", TokenType.OUTPUT, 4_000_000)

    store.insert(
        "event_raw",
        [
            # Trivial: tiny output, no tool calls, on the expensive model.
            store.event(
                tenant_id,
                "trivial-1",
                T0,
                model="claude-opus-4-5",
                team_id="platform",
                output_tokens=100,
                cost=500_000,
            ),
            # A normal-sized session on the cheap model, so it is "observed"
            # and can stand in as the alternative.
            store.event(
                tenant_id,
                "normal-1",
                T0,
                model="claude-haiku-4-5",
                team_id="platform",
                output_tokens=5000,
                cost=50_000,
            ),
        ],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, tenant_id, day, day)

    window = Window(tenant_id=tenant_id, start=day, end=day)
    candidates = detectors.detect_model_mix(tenant_id, window)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.subject_kind == "org"
    assert candidate.subject_key == ""
    assert candidate.evidence["top_model"] == "claude-opus-4-5"
    assert candidate.evidence["alternative_model"] == "claude-haiku-4-5"
    # 500_000 * (1 - 4/75) rounded.
    assert candidate.estimated_savings_micros == 473_333


def test_model_mix_is_silent_with_no_trivial_sessions(store, make_tenant):
    tenant = make_tenant("acme-model-mix-silent")
    tenant_id = str(tenant.pk)
    day = T0.date()

    _price("claude-opus-4-5", TokenType.OUTPUT, 75_000_000)

    store.insert(
        "event_raw",
        [
            store.event(
                tenant_id,
                "normal-1",
                T0,
                model="claude-opus-4-5",
                team_id="platform",
                output_tokens=5000,
                cost=500_000,
            )
        ],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, tenant_id, day, day)

    window = Window(tenant_id=tenant_id, start=day, end=day)
    assert detectors.detect_model_mix(tenant_id, window) == []


# ---------------------------------------------------------------------------
# context_heavy
# ---------------------------------------------------------------------------


def test_context_heavy_requires_a_sustained_run_not_one_busy_day(store, make_tenant):
    tenant = make_tenant("acme-context-heavy")
    tenant_id = str(tenant.pk)
    start_day = T0.date()

    events = []
    for offset in range(8):
        day_ts = T0 + timedelta(days=offset)
        events.append(
            store.event(
                tenant_id,
                f"heavy-{offset}",
                day_ts,
                model="claude-sonnet-4-5",
                team_id="platform",
                input_tokens=3000,
                output_tokens=100,
            )
        )
        # A second team stays under the sustained-day floor.
        if offset < 3:
            events.append(
                store.event(
                    tenant_id,
                    f"light-{offset}",
                    day_ts,
                    model="claude-sonnet-4-5",
                    team_id="research",
                    input_tokens=3000,
                    output_tokens=100,
                )
            )

    store.insert("event_raw", events, harness.EVENT_COLUMNS)
    end_day = start_day + timedelta(days=7)
    _flatten(store, tenant_id, start_day, end_day)

    window = Window(tenant_id=tenant_id, start=start_day, end=end_day)
    candidates = detectors.detect_context_heavy(tenant_id, window)

    flagged_teams = {c.subject_key for c in candidates}
    assert "platform" in flagged_teams
    assert "research" not in flagged_teams
    platform = next(c for c in candidates if c.subject_key == "platform")
    assert platform.estimated_savings_micros == 0
    assert platform.status is None  # engine auto-downgrades to informational


# ---------------------------------------------------------------------------
# idle_seats
# ---------------------------------------------------------------------------


def test_idle_seats_wraps_the_seat_ledger_without_reimplementing_it(monkeypatch, make_tenant):
    from analytics import spend as analytics_spend

    tenant = make_tenant("acme-idle-seats")
    tenant_id = str(tenant.pk)
    day = T0.date()

    class _FakeLedger:
        idle_micros = 42_000_000
        seats = ("s1", "s2")
        withheld_seats = 1

    monkeypatch.setattr(detectors, "seat_covered_by_developer", lambda window: {})
    monkeypatch.setattr(
        analytics_spend, "seat_ledger", lambda tenant_id, start, end, rates: _FakeLedger()
    )

    window = Window(tenant_id=tenant_id, start=day, end=day)
    candidates = detectors.detect_idle_seats(tenant_id, window)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.subject_kind == "seat"
    assert candidate.subject_key == ""
    assert candidate.estimated_savings_micros == 42_000_000
    assert candidate.evidence["withheld_seats"]["value"] == 1


def test_idle_seats_is_silent_when_nothing_is_idle(monkeypatch, make_tenant):
    from analytics import spend as analytics_spend

    tenant = make_tenant("acme-idle-seats-none")
    tenant_id = str(tenant.pk)
    day = T0.date()

    class _FakeLedger:
        idle_micros = 0
        seats = ()
        withheld_seats = 0

    monkeypatch.setattr(detectors, "seat_covered_by_developer", lambda window: {})
    monkeypatch.setattr(
        analytics_spend, "seat_ledger", lambda tenant_id, start, end, rates: _FakeLedger()
    )

    window = Window(tenant_id=tenant_id, start=day, end=day)
    assert detectors.detect_idle_seats(tenant_id, window) == []


# ---------------------------------------------------------------------------
# Grain invariant, across every detector
# ---------------------------------------------------------------------------


def test_no_detector_ever_names_a_developer(store, make_tenant, monkeypatch):
    """CLAUDE.md invariant 8 / the plan's explicit grain rule: every detector
    here must work at org/team/repo/model/seat grain and never resolve a
    developer -- which is what lets this whole app skip suppression."""
    from analytics import spend as analytics_spend

    tenant = make_tenant("acme-grain-check")
    tenant_id = str(tenant.pk)
    day = T0.date()

    _price("claude-opus-4-5", TokenType.OUTPUT, 75_000_000)
    _price("claude-haiku-4-5", TokenType.OUTPUT, 4_000_000)
    _price("claude-sonnet-4-5", TokenType.CACHE_CREATION, 3_750_000)
    UnpricedModel.objects.create(provider="anthropic", model="mystery-model")

    store.insert(
        "event_raw",
        [
            store.event(
                tenant_id,
                "trivial-1",
                T0,
                model="claude-opus-4-5",
                team_id="platform",
                developer_id="dev-should-never-leak",
                output_tokens=50,
                cost=500_000,
            ),
            store.event(
                tenant_id,
                "normal-1",
                T0,
                model="claude-haiku-4-5",
                team_id="platform",
                output_tokens=5000,
                cost=50_000,
            ),
            store.event(
                tenant_id,
                "bloat-1",
                T0,
                model="claude-sonnet-4-5",
                team_id="platform",
                cost=2_000_000,
                attributes={"cache_read_tokens": "50000", "cache_creation_tokens": "100000"},
            ),
            store.event(tenant_id, "mystery-1", T0, model="mystery-model", team_id="platform"),
        ],
        harness.EVENT_COLUMNS,
    )
    _flatten(store, tenant_id, day, day)

    class _FakeLedger:
        idle_micros = 1_000_000
        seats = ()
        withheld_seats = 0

    monkeypatch.setattr(detectors, "seat_covered_by_developer", lambda window: {})
    monkeypatch.setattr(
        analytics_spend, "seat_ledger", lambda tenant_id, start, end, rates: _FakeLedger()
    )

    window = Window(tenant_id=tenant_id, start=day, end=day)
    for kind, detect in detectors.DETECTORS.items():
        for candidate in detect(tenant_id, window):
            assert candidate.subject_kind != "developer", kind
            assert "dev-should-never-leak" not in repr(candidate.evidence), kind
            assert "developer_id" not in candidate.evidence, kind
