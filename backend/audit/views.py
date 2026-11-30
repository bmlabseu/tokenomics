"""The audit trail, read-only.

Admin-gated like the identity console: this is a list of who changed what,
which is a sharper object than most of what the product otherwise reports.
Filtered by `request.tenant` only -- never by an id or slug taken from the
query string, so there is no way to ask this endpoint about a tenant the
caller does not belong to.
"""

from __future__ import annotations

from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasTenantAccess, IsTenantAdmin
from audit.models import AuditEvent
from audit.serializers import AuditPageSerializer

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def _parse_limit(raw: str | None) -> int:
    if not raw:
        return DEFAULT_LIMIT
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


class AuditListView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "analytics"

    @extend_schema(responses=AuditPageSerializer)
    def get(self, request, **kwargs):
        params = request.query_params
        rows = AuditEvent.objects.filter(tenant=request.tenant)

        since = params.get("since")
        if since:
            rows = rows.filter(created_at__gte=since)
        until = params.get("until")
        if until:
            rows = rows.filter(created_at__lte=until)
        action = params.get("action")
        if action:
            rows = rows.filter(action=action)

        # Keyset, not offset: rows are ordered `-created_at, -id`, and ids are
        # assigned in the same order the rows were written, so "older than the
        # last id on this page" is exact and never skips or repeats a row
        # under concurrent writes the way an offset would.
        before = params.get("before")
        if before:
            try:
                rows = rows.filter(pk__lt=int(before))
            except ValueError:
                pass

        limit = _parse_limit(params.get("limit"))
        # One extra row, never rendered, just to know whether there is a next
        # page without a second query.
        page = list(rows[: limit + 1])
        has_more = len(page) > limit
        page = page[:limit]

        return Response(
            AuditPageSerializer(
                {
                    "events": page,
                    "next_before": page[-1].pk if has_more and page else None,
                }
            ).data
        )
