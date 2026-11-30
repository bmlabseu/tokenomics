"""The realized-savings loop: rescaling, the five verdicts, and cross-signal
isolation.

No ClickHouse needed -- `detectors.REMEASURE` is monkeypatched to return
controlled values, since what is under test here is `measure.py`'s own
arithmetic and bookkeeping, not any detector's SQL (those are proven in
`test_recommendations_clickhouse.py`).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from django.utils import timezone

from recommendations import detectors, measure
from recommendations.models import Recommendation, RecommendationEvent

pytestmark = pytest.mark.django_db

TODAY = date(2026, 6, 30)


def _make_open_recommendation(
    tenant, *, created_days_ago: int, kind: str, **overrides
) -> Recommendation:
    rec = Recommendation.objects.create(
        tenant=tenant,
        kind=kind,
        subject_kind=overrides.pop("subject_kind", Recommendation.SubjectKind.TEAM),
        subject_key=overrides.pop("subject_key", "platform"),
        # Original detection window sized to match the measured window
        # (created_days_ago -> today) by default, so `rescale` is a no-op and
        # each test below isolates the verdict thresholds it names.
        # `test_rescale_scales_the_estimate_to_the_measured_window` covers
        # rescaling itself.
        window_start=overrides.pop("window_start", TODAY - timedelta(days=created_days_ago)),
        window_end=overrides.pop("window_end", TODAY),
        basis=Recommendation.Basis.ESTIMATED,
        estimated_savings_micros=overrides.pop("estimated_savings_micros", 1_000_000),
        evidence={},
        status=overrides.pop("status", Recommendation.Status.OPEN),
        fingerprint=overrides.pop("fingerprint", f"fp-{kind}-{created_days_ago}"),
        **overrides,
    )
    # created_at is auto_now_add; backdate it directly, as the digest/budget
    # tests in this codebase do for the same reason (there is no supported
    # API to create a row in the past otherwise). Relative to the fixed
    # `TODAY` this file measures against, not the real wall clock -- `measure`
    # is always called with `today=TODAY` below.
    created_at = timezone.make_aware(
        datetime.combine(TODAY - timedelta(days=created_days_ago), datetime.min.time())
    )
    Recommendation.objects.filter(pk=rec.pk).update(created_at=created_at)
    rec.refresh_from_db()
    return rec


def test_a_recommendation_younger_than_min_age_is_not_measured(tenant_a, monkeypatch):
    monkeypatch.setitem(detectors.REMEASURE, "cache_bloat", lambda *a: 0)
    _make_open_recommendation(tenant_a, created_days_ago=1, kind=Recommendation.Kind.CACHE_BLOAT)

    assert measure.measure(today=TODAY) == 0


def test_a_fully_resolved_condition_is_realized(tenant_a, monkeypatch):
    monkeypatch.setitem(detectors.REMEASURE, "cache_bloat", lambda *a: 0)
    rec = _make_open_recommendation(
        tenant_a,
        created_days_ago=10,
        kind=Recommendation.Kind.CACHE_BLOAT,
        estimated_savings_micros=1_000_000,
    )

    assert measure.measure(today=TODAY) == 1
    rec.refresh_from_db()
    assert rec.verdict == Recommendation.Verdict.REALIZED
    assert rec.realized_savings_micros == rec.estimated_savings_micros
    assert rec.measured_at is not None


def test_a_condition_that_shrank_by_half_is_partial(tenant_a, monkeypatch):
    """50% reduction clears the 20% partial floor but not the 70% realized one."""
    monkeypatch.setitem(detectors.REMEASURE, "cache_bloat", lambda tenant, key, start, end: 500_000)
    rec = _make_open_recommendation(
        tenant_a,
        created_days_ago=10,
        kind=Recommendation.Kind.CACHE_BLOAT,
        estimated_savings_micros=1_000_000,
    )

    measure.measure(today=TODAY)
    rec.refresh_from_db()
    assert rec.verdict == Recommendation.Verdict.PARTIAL
    assert rec.realized_savings_micros == 500_000


def test_an_unchanged_condition_is_no_effect(tenant_a, monkeypatch):
    monkeypatch.setitem(detectors.REMEASURE, "model_mix", lambda tenant, key, start, end: 1_000_000)
    rec = _make_open_recommendation(
        tenant_a,
        created_days_ago=10,
        kind=Recommendation.Kind.MODEL_MIX,
        subject_kind=Recommendation.SubjectKind.ORG,
        subject_key="",
        estimated_savings_micros=1_000_000,
    )

    measure.measure(today=TODAY)
    rec.refresh_from_db()
    assert rec.verdict == Recommendation.Verdict.NO_EFFECT
    assert rec.realized_savings_micros == 0


def test_a_vanished_subject_is_not_measurable(tenant_a, monkeypatch):
    monkeypatch.setitem(detectors.REMEASURE, "idle_seats", lambda *a: None)
    rec = _make_open_recommendation(
        tenant_a,
        created_days_ago=10,
        kind=Recommendation.Kind.IDLE_SEATS,
        subject_kind=Recommendation.SubjectKind.SEAT,
        subject_key="",
        estimated_savings_micros=2_000_000,
    )

    measure.measure(today=TODAY)
    rec.refresh_from_db()
    assert rec.verdict == Recommendation.Verdict.NOT_MEASURABLE
    assert rec.realized_savings_micros is None


def test_rescale_scales_the_estimate_to_the_measured_window():
    # A 30-day estimate of 3_000_000 measured over 10 days rescales to
    # 1_000_000 -- the fair comparison point for "how much of it happened".
    assert measure.rescale(3_000_000, original_days=30, measured_days=10) == 1_000_000
    assert measure.rescale(1_000_000, original_days=0, measured_days=10) == 0


def test_measuring_never_calls_a_different_kinds_remeasure_function(tenant_a, monkeypatch):
    """Cross-signal isolation: a cache_bloat recommendation must only ever be
    re-measured by cache_bloat's own formula."""
    calls: list[str] = []

    def _cache_bloat(*args):
        calls.append("cache_bloat")
        return 0

    def _model_mix(*args):
        calls.append("model_mix")
        return 0

    monkeypatch.setitem(detectors.REMEASURE, "cache_bloat", _cache_bloat)
    monkeypatch.setitem(detectors.REMEASURE, "model_mix", _model_mix)

    _make_open_recommendation(tenant_a, created_days_ago=10, kind=Recommendation.Kind.CACHE_BLOAT)

    measure.measure(today=TODAY)

    assert calls == ["cache_bloat"]


def test_only_pending_open_or_acknowledged_recommendations_are_selected(tenant_a, monkeypatch):
    monkeypatch.setitem(detectors.REMEASURE, "cache_bloat", lambda *a: 0)

    dismissed = _make_open_recommendation(
        tenant_a,
        created_days_ago=10,
        kind=Recommendation.Kind.CACHE_BLOAT,
        status=Recommendation.Status.DISMISSED,
        fingerprint="fp-dismissed",
    )
    already_measured = _make_open_recommendation(
        tenant_a,
        created_days_ago=10,
        kind=Recommendation.Kind.CACHE_BLOAT,
        fingerprint="fp-already",
    )
    already_measured.verdict = Recommendation.Verdict.REALIZED
    already_measured.save(update_fields=["verdict"])

    acknowledged = _make_open_recommendation(
        tenant_a,
        created_days_ago=10,
        kind=Recommendation.Kind.CACHE_BLOAT,
        status=Recommendation.Status.ACKNOWLEDGED,
        fingerprint="fp-acknowledged",
    )

    measured = measure.measure(today=TODAY)

    assert measured == 1
    dismissed.refresh_from_db()
    already_measured.refresh_from_db()
    acknowledged.refresh_from_db()
    assert dismissed.verdict == Recommendation.Verdict.PENDING
    assert already_measured.verdict == Recommendation.Verdict.REALIZED
    assert acknowledged.verdict != Recommendation.Verdict.PENDING


def test_measuring_appends_a_verdict_changed_event(tenant_a, monkeypatch):
    monkeypatch.setitem(detectors.REMEASURE, "cache_bloat", lambda *a: 0)
    rec = _make_open_recommendation(
        tenant_a, created_days_ago=10, kind=Recommendation.Kind.CACHE_BLOAT
    )

    measure.measure(today=TODAY)

    event = RecommendationEvent.objects.get(
        recommendation=rec, kind=RecommendationEvent.Kind.VERDICT_CHANGED
    )
    assert event.from_value == Recommendation.Verdict.PENDING
    assert event.to_value == Recommendation.Verdict.REALIZED
