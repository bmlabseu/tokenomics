"""Wire shapes for the notifications settings API."""

from __future__ import annotations

from rest_framework import serializers

from notifications.models import BudgetRule, Notification, NotificationTarget


class NotificationTargetSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    kind = serializers.ChoiceField(choices=NotificationTarget.Kind.choices)
    address = serializers.CharField(max_length=500)
    has_secret = serializers.BooleanField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    revoked_at = serializers.DateTimeField(read_only=True, allow_null=True)


class CreateNotificationTargetSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=NotificationTarget.Kind.choices)
    address = serializers.CharField(max_length=500)
    # Only meaningful for `webhook`; ignored for `email`/`slack`. Write-only:
    # a stored secret is never echoed back, the same rule ingest and read API
    # keys already follow.
    secret = serializers.CharField(required=False, allow_blank=True, write_only=True)

    def validate(self, attrs):
        if attrs["kind"] == NotificationTarget.Kind.EMAIL:
            serializers.EmailField().run_validation(attrs["address"])
        elif not attrs["address"].startswith(("http://", "https://")):
            raise serializers.ValidationError({"address": "Must be an http(s) URL."})
        return attrs


def target_to_dict(target: NotificationTarget) -> dict:
    return {
        "id": target.pk,
        "kind": target.kind,
        "address": target.address,
        "has_secret": bool(target.secret_encrypted),
        "created_at": target.created_at,
        "revoked_at": target.revoked_at,
    }


class BudgetRuleSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    scope_kind = serializers.ChoiceField(choices=BudgetRule.ScopeKind.choices)
    scope_key = serializers.CharField(allow_blank=True)
    window = serializers.ChoiceField(choices=BudgetRule.Window.choices)
    threshold_usd_micros = serializers.IntegerField(min_value=1)
    target = serializers.IntegerField(source="target_id")
    enabled = serializers.BooleanField()
    last_fired_at = serializers.DateTimeField(allow_null=True, read_only=True)
    created_at = serializers.DateTimeField(read_only=True)

    def validate(self, attrs):
        if attrs["scope_kind"] != BudgetRule.ScopeKind.ORG and not attrs.get("scope_key"):
            raise serializers.ValidationError({"scope_key": "Required unless scope_kind is 'org'."})
        return attrs


class BudgetRulePatchSerializer(serializers.Serializer):
    threshold_usd_micros = serializers.IntegerField(min_value=1, required=False)
    enabled = serializers.BooleanField(required=False)
    target = serializers.IntegerField(source="target_id", required=False)


class NotificationLogSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=Notification.Kind.choices)
    target_label = serializers.CharField()
    sent_at = serializers.DateTimeField()
    success = serializers.BooleanField()
    error = serializers.CharField(allow_blank=True)
    payload_digest = serializers.CharField()


class NotificationLogPageSerializer(serializers.Serializer):
    events = NotificationLogSerializer(many=True)
    next_before = serializers.IntegerField(allow_null=True)
