"""Evaluate every detector for one tenant and upsert what they found.

Upsert, not insert: `detectors.fingerprint` gives a re-run over a slightly
later window the same identity as yesterday's run found the same underlying
condition, so this updates the existing row's evidence and window rather than
piling up a duplicate the panel would show twice.
"""

from __future__ import annotations

from recommendations import detectors
from recommendations.models import Recommendation, RecommendationEvent


def _status_for(kind: str, requested: str | None) -> str:
    """Enforce `BASIS`'s informational/open split regardless of what a
    detector's `Candidate.status` says -- the auto-downgrade CLAUDE.md's plan
    calls for, so a detector cannot make an unactionable finding look
    actionable by mistake."""
    basis = detectors.BASIS[kind]
    if basis.default_status == Recommendation.Status.INFORMATIONAL:
        return Recommendation.Status.INFORMATIONAL
    return requested or basis.default_status


def evaluate(tenant_id: str, window) -> int:
    """Run every detector once and upsert its candidates. Returns the count
    of rows created or refreshed."""
    touched = 0
    for kind, detect in detectors.DETECTORS.items():
        basis = detectors.BASIS[kind]
        for candidate in detect(tenant_id, window):
            status = _status_for(candidate.kind, candidate.status)
            fp = detectors.fingerprint(
                candidate.kind,
                candidate.subject_kind,
                candidate.subject_key,
                candidate.estimated_savings_micros,
            )
            existing = Recommendation.objects.filter(tenant_id=tenant_id, fingerprint=fp).first()
            if existing is None:
                rec = Recommendation.objects.create(
                    tenant_id=tenant_id,
                    kind=candidate.kind,
                    subject_kind=candidate.subject_kind,
                    subject_key=candidate.subject_key,
                    window_start=candidate.window_start,
                    window_end=candidate.window_end,
                    basis=basis.basis,
                    estimated_savings_micros=candidate.estimated_savings_micros,
                    evidence=candidate.evidence,
                    status=status,
                    fingerprint=fp,
                )
                RecommendationEvent.objects.create(
                    tenant_id=tenant_id,
                    recommendation=rec,
                    kind=RecommendationEvent.Kind.CREATED,
                    to_value=status,
                )
            else:
                # A human's own decision (`acknowledged`/`dismissed`) survives
                # a re-detection: only the evidence and the window it was
                # computed over refresh. Resurrecting a dismissed finding
                # every time the detector re-fires would make dismissal
                # meaningless. Overwritten rather than widened: `cost_outlier`
                # reports the single day it flagged, so widening would make a
                # week-old spike look like it is still happening today.
                existing.window_start = candidate.window_start
                existing.window_end = candidate.window_end
                existing.evidence = candidate.evidence
                existing.estimated_savings_micros = candidate.estimated_savings_micros
                existing.save(
                    update_fields=[
                        "window_start",
                        "window_end",
                        "evidence",
                        "estimated_savings_micros",
                        "updated_at",
                    ]
                )
            touched += 1
    return touched
