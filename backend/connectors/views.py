"""REST surface for the generic connector registry.

This covers exactly the providers that live in `connectors.base`'s registry --
Mistral, DeepSeek, AWS Bedrock, Google Vertex Agent Engine, Anthropic Claude
Code usage -- via the one shared `ConnectorConnection` model. It deliberately
does not cover `tenants.models.AnthropicConnection` or
`connectors.litellm.LiteLLMConnection`: both are one-to-one models with their
own probe/poll paths predating this registry, and folding them in is a
follow-up, not this plan.

Connection management is admin-gated (`IsTenantAdmin`) because a credential is
a write to a secret store, not organisation configuration in the sense the
data policy is -- the read side (which providers are connected, whether the
last sync failed) is open to any member for the same reason `PolicyView`'s GET
is: someone whose numbers look wrong deserves to see why without asking an
admin.

Every create and probe goes through `_probe`, which builds the provider from
the *submitted* credential and calls `.probe()` before anything is persisted.
The alternative -- save first, let the scheduled sync discover a bad key -- is
strictly worse: the admin finds out from a `last_error` column hours later
instead of from the response to the request they just made, and in the
meantime nothing was actually being measured.
"""

from __future__ import annotations

import logging

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasTenantAccess, IsTenantAdmin
from audit.record import Action, record
from connectors import base
from connectors.generic import ConnectorConnection
from connectors.reconcile import reconciliation_by_provider
from connectors.serializers import (
    ConnectorConnectionSerializer,
    ConnectorCreateSerializer,
    ConnectorDescriptorSerializer,
    ConnectorListResponseSerializer,
    ConnectorProbeSerializer,
    ProbeResultSerializer,
    ReconciliationResponseSerializer,
    ReconciliationWindowSerializer,
)

logger = logging.getLogger(__name__)


def _probe(
    provider_key: str, creds: dict, config: dict, *, tenant_id: int
) -> tuple[base.ProbeResult | None, Response | None]:
    """Build a provider from an as-yet-unsaved credential and probe it.

    Returns `(result, None)` when the probe ran (whether or not the credential
    was accepted -- that is `result.ok`), or `(None, response)` when the
    attempt itself failed and the caller should return `response` as-is.

    Three failure shapes need three different statuses: a credential the
    provider actively rejects is 400, so the admin can fix the form; a rate
    limit is 429 with `Retry-After`, so a client can honour it; anything else
    -- a network error, a malformed vendor response, a provider with no
    `from_config` -- is 502 with a message that never repeats the exception
    text. That text comes from a vendor's HTTP client and can embed the very
    credential that just failed to authenticate.
    """
    try:
        provider_cls = base.get(provider_key)
    except base.ProviderError as exc:
        return None, Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    maker = getattr(provider_cls, "from_config", None)
    if maker is None:
        # Registered but not yet wired for credential-driven construction --
        # true today of at least one provider in this registry. Refusing here
        # is a 400, not a 500: the caller asked for something this endpoint
        # cannot do yet, not something that crashed.
        return None, Response(
            {
                "detail": (
                    f"{provider_cls.display_name} cannot be connected through this endpoint yet."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        provider = maker(tenant_id=tenant_id, creds=creds, config=config)
        result = provider.probe()
    except base.RateLimited as exc:
        response = Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        response["Retry-After"] = str(exc.retry_after_seconds)
        return None, response
    except base.ProviderError as exc:
        return None, Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except Exception:
        logger.exception("Provider %s raised while probing a submitted credential", provider_key)
        return None, Response(
            {"detail": "Could not reach the provider to verify this credential."},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    return result, None


class ConnectorListView(APIView):
    """`GET`/`POST settings/connectors`: the registry, and this tenant's connections to it."""

    def get_permissions(self) -> list[BasePermission]:
        if self.request.method == "POST":
            return [HasTenantAccess(), IsTenantAdmin()]
        return [HasTenantAccess()]

    def get_throttles(self):
        # A read of what is connected is exactly as cheap as any other
        # settings read; a write that tries a credential against a live
        # vendor is not, so it gets the tighter budget the rest of the
        # settings-write surface shares.
        self.throttle_scope = "settings_write" if self.request.method == "POST" else "analytics"
        return super().get_throttles()

    @extend_schema(responses=ConnectorListResponseSerializer)
    def get(self, request, **kwargs):
        available = ConnectorDescriptorSerializer(base.available(), many=True).data
        connections = ConnectorConnectionSerializer(
            ConnectorConnection.objects.filter(tenant=request.tenant).order_by("provider"),
            many=True,
        ).data
        return Response({"available": available, "connections": connections})

    @extend_schema(request=ConnectorCreateSerializer, responses=ConnectorConnectionSerializer)
    def post(self, request, **kwargs):
        params = ConnectorCreateSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        provider = params.validated_data["provider"]
        creds = params.validated_data["creds"]
        config = params.validated_data.get("config") or {}

        result, error_response = _probe(provider, creds, config, tenant_id=request.tenant.pk)
        if error_response is not None:
            return error_response
        if not result.ok:
            return Response(
                {
                    "detail": result.hint or "Credential rejected",
                    "probe": ProbeResultSerializer(result).data,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # update_or_create rather than create: reconnecting an existing
        # provider (a rotated key, a corrected region) replaces the row in
        # place instead of tripping the (tenant, provider) unique constraint.
        connection, _ = ConnectorConnection.objects.update_or_create(
            tenant=request.tenant,
            provider=provider,
            defaults={
                "config": config,
                "enabled": True,
                "last_error": "",
                "last_error_at": None,
            },
        )
        connection.set_creds(creds)
        connection.save()

        record(
            request,
            Action.CONNECTOR_CREATED,
            connection,
            target_id=connection.provider,
            after={"provider": connection.provider, "enabled": connection.enabled},
        )

        return Response(
            ConnectorConnectionSerializer(connection).data, status=status.HTTP_201_CREATED
        )


class ConnectorDetailView(APIView):
    """`DELETE`/`PATCH settings/connectors/{provider}`: one tenant's connection."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def _get_connection(self, request, provider: str) -> ConnectorConnection | None:
        return ConnectorConnection.objects.filter(tenant=request.tenant, provider=provider).first()

    def delete(self, request, provider: str, **kwargs):
        connection = self._get_connection(request, provider)
        if connection is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        before = {"provider": connection.provider, "enabled": connection.enabled}
        connection.delete()
        record(
            request,
            Action.CONNECTOR_DELETED,
            "ConnectorConnection",
            target_id=provider,
            before=before,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(responses=ConnectorConnectionSerializer)
    def patch(self, request, provider: str, **kwargs):
        connection = self._get_connection(request, provider)
        if connection is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        enabled = request.data.get("enabled")
        if not isinstance(enabled, bool):
            return Response(
                {"detail": "enabled must be a boolean"}, status=status.HTTP_400_BAD_REQUEST
            )
        connection.enabled = enabled
        connection.save(update_fields=["enabled"])
        return Response(ConnectorConnectionSerializer(connection).data)


class ConnectorProbeView(APIView):
    """`POST connectors/{provider}/probe`: test a credential without storing it."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(request=ConnectorProbeSerializer, responses=ProbeResultSerializer)
    def post(self, request, provider: str, **kwargs):
        params = ConnectorProbeSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        creds = params.validated_data["creds"]
        config = params.validated_data.get("config") or {}

        result, error_response = _probe(provider, creds, config, tenant_id=request.tenant.pk)
        if error_response is not None:
            return error_response
        # Whether or not the credential was accepted, this returns 200: `ok`
        # and `hint` carry the outcome, and a probe failing is not the request
        # failing -- that is exactly what the caller asked to find out.
        return Response(ProbeResultSerializer(result).data)


class ReconciliationView(APIView):
    """`GET settings/connectors/reconciliation`: vendor vs derived, by provider."""

    permission_classes = [HasTenantAccess]
    throttle_scope = "analytics"

    @extend_schema(responses=ReconciliationResponseSerializer)
    def get(self, request, **kwargs):
        params = ReconciliationWindowSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        start = params.validated_data["start"]
        end = params.validated_data["end"]

        by_provider = reconciliation_by_provider(request.tenant.pk, start, end)
        providers = [{"provider": key, **value} for key, value in by_provider.items()]

        payload = {"start": start, "end": end, "providers": providers}
        return Response(ReconciliationResponseSerializer(payload).data)
