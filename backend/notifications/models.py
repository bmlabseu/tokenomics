"""Delivery targets, budget rules, and the append-only send log."""

from __future__ import annotations

from django.conf import settings
from django.db import models

from connectors import secrets


class Immutable(RuntimeError):
    """Raised on any attempt to update or delete a Notification row."""


class NotificationTarget(models.Model):
    """Where a digest or a budget alert gets delivered."""

    class Kind(models.TextChoices):
        EMAIL = "email", "Email"
        WEBHOOK = "webhook", "Webhook"
        SLACK = "slack", "Slack incoming webhook"

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.CASCADE, related_name="notification_targets"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    # An email address for `email`, a URL for `webhook` and `slack` alike --
    # one column rather than three nullable ones, because exactly one of them
    # is ever meaningful for a given `kind` and a NULL that means "not this
    # kind" is a NULL nobody can query their way out of.
    address = models.CharField(max_length=500)
    # HMAC signing key for `webhook` deliveries. Encrypted at rest through
    # connectors.secrets -- the same envelope every other stored credential in
    # this codebase uses, and the reason `rotate_secrets` (backend/connectors)
    # walks this table alongside connector and VCS credentials.
    secret_encrypted = models.BinaryField(null=True, blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["tenant", "kind"])]

    def __str__(self) -> str:
        return f"{self.kind}:{self.address}"

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None

    def set_secret(self, plaintext: str | None) -> None:
        self.secret_encrypted = secrets.encrypt(plaintext) if plaintext else None

    def get_secret(self) -> str | None:
        if not self.secret_encrypted:
            return None
        return secrets.decrypt(self.secret_encrypted)


class BudgetRule(models.Model):
    """Fire a notification once per window when a scope's spend crosses a threshold."""

    class ScopeKind(models.TextChoices):
        ORG = "org", "Whole organisation"
        TEAM = "team", "Team"
        REPO = "repo", "Repository"
        DEVELOPER = "developer", "Developer"

    class Window(models.TextChoices):
        DAY = "day", "Day"
        WEEK = "week", "Week"
        MONTH = "month", "Month"

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.CASCADE, related_name="budget_rules"
    )
    scope_kind = models.CharField(max_length=16, choices=ScopeKind.choices)
    # Blank for ORG; the team's external_id, the repo_key, or the developer's
    # Postgres pk (as a string, matching how ClickHouse stores developer_id)
    # for the other three -- see notifications.budgets for how each is bound.
    scope_key = models.CharField(max_length=255, blank=True)
    window = models.CharField(max_length=10, choices=Window.choices)
    threshold_usd_micros = models.BigIntegerField()

    target = models.ForeignKey(
        NotificationTarget, on_delete=models.CASCADE, related_name="budget_rules"
    )
    enabled = models.BooleanField(default=True)
    # Set the moment the rule fires, and read back on the next evaluation:
    # "already fired this window" is decided by comparing this against the
    # window's own start, not by a separate counter that could drift from it.
    last_fired_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["tenant", "enabled"])]

    def __str__(self) -> str:
        return f"{self.scope_kind}:{self.scope_key or '*'} > {self.threshold_usd_micros}"


class Notification(models.Model):
    """One delivery attempt, recorded once and never edited.

    Append-only for the same reason AuditEvent is: "did the budget alert
    actually go out" is a question support needs to answer from a row, not
    from a log line that rotated out three weeks ago.
    """

    class Kind(models.TextChoices):
        DIGEST = "digest", "Weekly digest"
        BUDGET_ALERT = "budget_alert", "Budget alert"
        TEST = "test", "Test notification"
        # backend/recommendations' weekly digest of new, non-dismissed
        # findings -- its own Kind rather than reusing DIGEST, so the
        # delivery log can tell "your weekly spend digest" from "new
        # recommendations" apart without parsing the body.
        RECOMMENDATION = "recommendation", "Recommendation digest"

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.PROTECT, related_name="notifications"
    )
    rule = models.ForeignKey(
        BudgetRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="notifications"
    )
    # Kept alongside the FK, like AuditEvent.actor_label: a target deleted
    # after the fact must not erase where a past notification went.
    target = models.ForeignKey(NotificationTarget, null=True, blank=True, on_delete=models.SET_NULL)
    target_label = models.CharField(max_length=520)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    sent_at = models.DateTimeField(auto_now_add=True)
    # A fingerprint of the payload, never the payload itself -- this is a
    # delivery log, not a second copy of the tenant's numbers sitting around
    # for a different retention clock.
    payload_digest = models.CharField(max_length=64)
    success = models.BooleanField(default=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-sent_at", "-id"]
        indexes = [
            models.Index(fields=["tenant", "sent_at"]),
            models.Index(fields=["tenant", "kind"]),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise Immutable("Notification is append-only; create a new row")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise Immutable("Notification is append-only; it cannot be deleted")
