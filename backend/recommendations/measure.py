"""The realized-savings loop.

A recommendation that sits at `pending` forever is a claim nobody ever
checked. Once an `open`/`acknowledged` recommendation is at least
`MIN_AGE_DAYS` old, this re-runs its own detector's formula -- never a
different detector's, per CLAUDE.md's "never cross signals" -- over the
window from creation to today, rescales the original estimate to that
window's length, and assigns a verdict:

    realized       measured reduction is at least 70% of the rescaled estimate
    partial        at least 20%
    no_effect      less than 20% -- the condition the detector flagged is
                   still there
    not_measurable the subject (team, model, seat) is no longer observed at
                   all in the measured window

Every recommendation is measured exactly once: `measure` only selects rows
whose `verdict` is still `pending`, and this always assigns a terminal one.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.utils import timezone

from recommendations import detectors
from recommendations.models import Recommendation, RecommendationEvent

MIN_AGE_DAYS = 3
REALIZED_THRESHOLD = 0.70
PARTIAL_THRESHOLD = 0.20


def rescale(estimate_micros: int, original_days: int, measured_days: int) -> int:
    """The estimate, scaled from the window it was computed over to the
    window actually measured -- so a 30-day estimate is not compared against
    a 4-day measurement as if they covered the same amount of time."""
    if original_days <= 0:
        return 0
    return round(estimate_micros * measured_days / original_days)


def _verdict_for(rescaled_estimate: int, current_value: int) -> tuple[str, int]:
    """(verdict, realized_savings_micros) from what the same formula measures now.

    `reduction` is how much the modelled condition has shrunk since detection
    -- the estimate minus what the same computation returns today. Floored at
    zero: a condition that got *worse* is `no_effect`, not a negative saving.
    """
    reduction = max(0, rescaled_estimate - current_value)
    ratio = reduction / rescaled_estimate if rescaled_estimate > 0 else 0.0
    if ratio >= REALIZED_THRESHOLD:
        return Recommendation.Verdict.REALIZED, reduction
    if ratio >= PARTIAL_THRESHOLD:
        return Recommendation.Verdict.PARTIAL, reduction
    return Recommendation.Verdict.NO_EFFECT, reduction


def measure(*, today: date | None = None) -> int:
    """Measure every eligible recommendation. Returns the count measured."""
    today = today or timezone.now().date()
    cutoff = today - timedelta(days=MIN_AGE_DAYS)

    eligible = Recommendation.objects.filter(
        status__in=[Recommendation.Status.OPEN, Recommendation.Status.ACKNOWLEDGED],
        verdict=Recommendation.Verdict.PENDING,
        created_at__date__lte=cutoff,
    )

    measured = 0
    for rec in eligible:
        remeasure = detectors.REMEASURE.get(rec.kind)
        if remeasure is None:
            # No remeasure function means this kind never reaches `open`
            # status in the first place (see detectors.REMEASURE's comment),
            # so this is defensive rather than a path any real row takes.
            continue

        start = rec.created_at.date()
        end = today
        original_days = max(1, (rec.window_end - rec.window_start).days + 1)
        measured_days = max(1, (end - start).days + 1)

        current_value = remeasure(str(rec.tenant_id), rec.subject_key, start, end)
        rescaled_estimate = rescale(rec.estimated_savings_micros, original_days, measured_days)

        before_verdict = rec.verdict
        if current_value is None:
            verdict = Recommendation.Verdict.NOT_MEASURABLE
            realized_savings = None
        else:
            verdict, realized_savings = _verdict_for(rescaled_estimate, current_value)

        rec.verdict = verdict
        rec.realized_savings_micros = realized_savings
        rec.measured_at = timezone.now()
        rec.save(update_fields=["verdict", "realized_savings_micros", "measured_at", "updated_at"])

        RecommendationEvent.objects.create(
            tenant_id=rec.tenant_id,
            recommendation=rec,
            kind=RecommendationEvent.Kind.VERDICT_CHANGED,
            from_value=before_verdict,
            to_value=verdict,
            detail={
                "realized_savings_micros": realized_savings,
                "rescaled_estimate_micros": rescaled_estimate,
                "measured_days": measured_days,
            },
        )
        measured += 1

    return measured
