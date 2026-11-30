"""The append-only event row.

Mirrors `attribution.models._AppendOnly` deliberately by copying, not
importing: this app has no reason to depend on the attribution engine, and the
pattern is nine lines.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class Immutable(RuntimeError):
    """Raised on any attempt to update or delete an audit row."""


class AuditEvent(models.Model):
    """One privileged action, recorded once and never edited.

    Append-only at the model layer, not only by convention: an audit trail
    that can be tidied after the fact is worth nothing to the works council
    that asked for it.
    """

    tenant = models.ForeignKey(
        "tenants.Tenant", on_delete=models.PROTECT, related_name="audit_events"
    )
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    # Kept alongside the FK: a deleted or renamed account must not erase who acted.
    actor_label = models.CharField(max_length=254)
    action = models.CharField(max_length=64, db_index=True)
    target_type = models.CharField(max_length=64)
    target_id = models.CharField(max_length=64, blank=True)
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    # NULL, not "": until plan 013's middleware lands, no request ever has one,
    # and that is a different fact from a middleware that ran and found nothing.
    request_id = models.CharField(max_length=32, null=True, blank=True)  # noqa: DJ001
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["tenant", "created_at"]),
            models.Index(fields=["tenant", "action"]),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise Immutable("AuditEvent is append-only; create a new row")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise Immutable("AuditEvent is append-only; it cannot be deleted")
