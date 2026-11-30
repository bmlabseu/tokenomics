"""Shapes for the connectors REST surface.

Two kinds of object cross this boundary and they must never be confused: a
`ConnectorDescriptor` describes a provider *class* (what the registry can do,
before any tenant has connected it), and a `ConnectorConnectionSerializer`
describes a stored `ConnectorConnection` row (what one tenant actually
connected). The connection serializer is deliberately an explicit field list,
never `fields = "__all__"` -- that is the one line standing between this
module and a credential leaking into a response the moment someone adds a
column to the model.
"""

from __future__ import annotations

from datetime import date, timedelta

from rest_framework import serializers

from connectors import base
from connectors.generic import ConnectorConnection


class ConnectorDescriptorSerializer(serializers.Serializer):
    """One registered provider *class*, not a tenant's connection to it."""

    key = serializers.CharField()
    display_name = serializers.CharField()
    kind = serializers.SerializerMethodField()
    capabilities = serializers.SerializerMethodField()

    def get_kind(self, provider_cls: type[base.BaseProvider]) -> str:
        # A deployed-agent platform reports agent spend, not a person's -- the
        # UI renders the two families differently, so the split has to survive
        # the wire.
        return "managed_agent" if issubclass(provider_cls, base.ManagedAgentProvider) else "usage"

    def get_capabilities(self, provider_cls: type[base.BaseProvider]) -> list[str]:
        return sorted(str(capability) for capability in provider_cls.capabilities)


class ConnectorConnectionSerializer(serializers.ModelSerializer):
    """A stored connection, read-only, and never the credential.

    The encrypted credential column and its decrypted accessor are left out by
    not being named in `Meta.fields` -- an explicit allow-list rather than an
    exclude-list, so a future field on the model does not appear here by
    accident.
    """

    class Meta:
        model = ConnectorConnection
        fields = ["provider", "config", "enabled", "synced_at", "last_error", "last_error_at"]
        read_only_fields = fields


class ConnectorListResponseSerializer(serializers.Serializer):
    available = ConnectorDescriptorSerializer(many=True)
    connections = ConnectorConnectionSerializer(many=True)


class _ProviderCredsSerializer(serializers.Serializer):
    """The two fields every probe needs: a credential and its non-secret config.

    Shared by create and probe-only so the two paths validate the same input
    the same way; only what happens after a successful probe differs.
    """

    creds = serializers.DictField(write_only=True)
    config = serializers.DictField(required=False, default=dict)


class ConnectorCreateSerializer(_ProviderCredsSerializer):
    provider = serializers.CharField()

    def validate_provider(self, value: str) -> str:
        # Not a ChoiceField: its `choices` would be frozen to whatever was
        # registered at import time, which is wrong the moment a test (or a
        # plugin) registers a provider afterward. Checking `base.available()`
        # here reads the registry live, on every request.
        if value not in {provider_cls.key for provider_cls in base.available()}:
            raise serializers.ValidationError(f"Unknown provider: {value!r}")
        return value


class ConnectorProbeSerializer(_ProviderCredsSerializer):
    """Same creds/config shape as create; the provider comes from the URL."""


class ProbeResultSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
    hint = serializers.CharField()
    detail = serializers.DictField()


class ProviderReconciliationSerializer(serializers.Serializer):
    provider = serializers.CharField()
    # Raw micros, not an envelope: these are reconciliation inputs feeding a
    # comparison, never a figure displayed as spend on its own (CLAUDE.md
    # invariant 5), so they carry none of the estimated/attribution wrapping
    # a displayed metric would need.
    vendor_micros = serializers.IntegerField(allow_null=True)
    derived_micros = serializers.IntegerField(allow_null=True)
    delta_micros = serializers.IntegerField(allow_null=True)
    rows = serializers.IntegerField()
    provisional = serializers.BooleanField()


class ReconciliationResponseSerializer(serializers.Serializer):
    start = serializers.DateField()
    end = serializers.DateField()
    providers = ProviderReconciliationSerializer(many=True)


class ReconciliationWindowSerializer(serializers.Serializer):
    """`start`/`end` query params, defaulting to a trailing 30 days.

    Deliberately not `analytics.views.WindowParams`: that helper also parses
    `tz` and `granularity` for bucketed charts, neither of which reconciliation
    needs, and pulling it in would tie this view to `TenantScopedView`'s
    `CanReadAnalytics` permission instead of the plain `HasTenantAccess` this
    endpoint actually wants (any member may see reconciliation drift).
    """

    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)

    def validate(self, attrs: dict) -> dict:
        attrs.setdefault("end", date.today())
        attrs.setdefault("start", attrs["end"] - timedelta(days=30))
        if attrs["start"] > attrs["end"]:
            raise serializers.ValidationError("start must not be after end")
        return attrs
