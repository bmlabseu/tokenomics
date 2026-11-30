"""Cost recommendations: a detector's finding, and its append-only history.

`Recommendation` is a persisted, upsertable claim -- "this team's cache writes
look wasteful" -- so it can carry a status a human sets (`acknowledged`,
`dismissed`) and a verdict the realized-savings loop sets later (`measure.py`).
`RecommendationEvent` is the immutable log of every transition either of those
fields ever made, for the same reason `notifications.Notification` is
append-only: "did this recommendation actually get dismissed on the 3rd, or
is that a story someone is telling after the fact" has to be answerable from a
row, not a mutable field that already forgot.

Grain discipline is deliberate and load-bearing: `subject_kind` is one of
`org`, `team`, `repo`, `model`, `seat` -- never `developer`. CLAUDE.md's
suppression invariant (8) applies to person-grain data; a table that can never
hold a developer_id has nothing to suppress, so `recommendations` needs no
`DataPolicy`/`Scope` machinery at all. See `detectors.py`'s module docstring
for why every detector honours this.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class Immutable(RuntimeError):
    """Raised on any attempt to update or delete a RecommendationEvent row."""


class Recommendation(models.Model):
    """One detector's finding for one subject, upserted by fingerprint.

    `fingerprint` is what makes a detector idempotent across daily
    re-evaluation: `engine.evaluate` hashes kind + subject + a quantised
    estimate (see `detectors.fingerprint`) so a re-run that finds the same
    underlying condition updates this row's evidence and window rather than
    minting a duplicate the panel would show twice.
    """

    class Kind(models.TextChoices):
        UNPRICED_MODELS = "unpriced_models", "Unpriced models"
        CACHE_BLOAT = "cache_bloat", "Cache bloat"
        COST_OUTLIER = "cost_outlier", "Cost outlier"
        MODEL_MIX = "model_mix", "Model mix"
        CONTEXT_HEAVY = "context_heavy", "Context heavy"
        IDLE_SEATS = "idle_seats", "Idle seats"

    class SubjectKind(models.TextChoices):
        ORG = "org", "Organisation"
        TEAM = "team", "Team"
        REPO = "repo", "Repository"
        MODEL = "model", "Model"
        SEAT = "seat", "Seats"

    class Basis(models.TextChoices):
        MEASURED = "measured", "Measured"
        ESTIMATED = "estimated", "Estimated"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        DISMISSED = "dismissed", "Dismissed"
        # A detector-created terminal state for findings with nothing to act
        # on (an unpriced model, a cost spike, a sustained-context pattern with
        # no substitutable saving) -- never reachable through the status API,
        # only ever set by `engine.evaluate`.
        INFORMATIONAL = "informational", "Informational"

    class Verdict(models.TextChoices):
        PENDING = "pending", "Pending"
        REALIZED = "realized", "Realized"
        PARTIAL = "partial", "Partial"
        NO_EFFECT = "no_effect", "No effect"
        # The subject (team, model, seat) this recommendation was about is no
        # longer observed at all in the measurement window -- distinct from
        # `no_effect`, which means it is still there and nothing changed.
        NOT_MEASURABLE = "not_measurable", "Not measurable"

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.CASCADE, related_name="recommendations"
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    subject_kind = models.CharField(max_length=16, choices=SubjectKind.choices)
    # Blank for ORG-grain and the org-wide `seat` aggregate; a team's
    # external_id, a repo_key, or a model string otherwise.
    subject_key = models.CharField(max_length=255, blank=True)

    window_start = models.DateField()
    window_end = models.DateField()

    basis = models.CharField(max_length=16, choices=Basis.choices)
    # Integer micros, never a float (CLAUDE.md invariant 4). Zero for the
    # `informational` kinds, which have nothing to size.
    estimated_savings_micros = models.BigIntegerField(default=0)
    # Metric-envelope dicts and detector-specific supporting figures --
    # `detectors.py` builds this, `serializers.recommendation_to_dict` passes
    # it through untouched.
    evidence = models.JSONField(default=dict, blank=True)

    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    # sha256 hex digest; see `detectors.fingerprint`.
    fingerprint = models.CharField(max_length=64)

    verdict = models.CharField(max_length=16, choices=Verdict.choices, default=Verdict.PENDING)
    realized_savings_micros = models.BigIntegerField(null=True, blank=True)
    measured_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "fingerprint"],
                name="recommendations_recommendation_unique_fingerprint",
            )
        ]
        indexes = [
            models.Index(fields=["tenant", "status"]),
            models.Index(fields=["tenant", "kind"]),
            models.Index(fields=["tenant", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.kind}:{self.subject_kind}:{self.subject_key or '*'}"


class RecommendationEvent(models.Model):
    """Append-only transition log for one `Recommendation`.

    Same shape and the same reason as `notifications.Notification`: a
    dismissal, an acknowledgement, or a verdict the realized loop assigned is
    a fact about what happened, not a field to overwrite in place.
    """

    class Kind(models.TextChoices):
        CREATED = "created", "Created"
        STATUS_CHANGED = "status_changed", "Status changed"
        VERDICT_CHANGED = "verdict_changed", "Verdict changed"

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.CASCADE, related_name="recommendation_events"
    )
    recommendation = models.ForeignKey(
        Recommendation, on_delete=models.CASCADE, related_name="events"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    from_value = models.CharField(max_length=32, blank=True)
    to_value = models.CharField(max_length=32, blank=True)
    # Kept alongside the FK, like AuditEvent.actor_label: a user removed later
    # must not erase who acted on a recommendation.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    actor_label = models.CharField(max_length=255, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["tenant", "recommendation"])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise Immutable("RecommendationEvent is append-only; create a new row")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise Immutable("RecommendationEvent is append-only; it cannot be deleted")
