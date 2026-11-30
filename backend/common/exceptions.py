"""DRF exception handling. Every error response carries a request id."""

from __future__ import annotations

import logging
import uuid

from django.http import Http404
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_handler

from analytics.guard import TenantQueryBusy

logger = logging.getLogger(__name__)


def handler(exc, context):
    request = context.get("request")
    request_id = getattr(request, "request_id", None) or uuid.uuid4().hex[:16]

    # Over-concurrency is retryable, not a failure. Mirrors the OTLP receiver's
    # contract so every client in the system sees the same backpressure shape.
    if isinstance(exc, TenantQueryBusy):
        response = Response(
            {
                "detail": "Too many concurrent queries for this organisation.",
                "request_id": request_id,
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
        response["Retry-After"] = "5"
        return response

    response = drf_handler(exc, context)

    if response is None:
        # Unhandled. Log with context, return an opaque body -- a stack trace in
        # a response is both a leak and useless to the caller.
        logger.exception(
            "Unhandled exception",
            extra={
                "request_id": request_id,
                "path": getattr(request, "path", None),
                "tenant_id": getattr(getattr(request, "tenant", None), "pk", None),
            },
        )
        return Response(
            {"detail": "Internal server error.", "request_id": request_id},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    if isinstance(exc, Http404):
        # Deliberately identical whether the tenant does not exist or the caller
        # simply has no membership -- see accounts.permissions.HasTenantAccess.
        response.data = {"detail": "Not found.", "request_id": request_id}
        return response

    if isinstance(response.data, dict):
        response.data.setdefault("request_id", request_id)
    else:
        response.data = {"detail": response.data, "request_id": request_id}

    return response
