"""Wire shapes for the read-only audit trail endpoint."""

from __future__ import annotations

from rest_framework import serializers


class AuditEventSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    # The label, not the FK: a deleted or renamed account must not erase who
    # acted, so this is the value AuditEvent stored at write time.
    actor = serializers.CharField(source="actor_label")
    action = serializers.CharField()
    target_type = serializers.CharField()
    target_id = serializers.CharField()
    before = serializers.JSONField(allow_null=True)
    after = serializers.JSONField(allow_null=True)
    request_id = serializers.CharField(allow_null=True)


class AuditPageSerializer(serializers.Serializer):
    events = AuditEventSerializer(many=True)
    # The id to pass as `before` for the next page; null on the last one.
    next_before = serializers.IntegerField(allow_null=True)
