"""`GET /api/v1/orgs/<slug>/quota`: the latest vendor-quota reading this
tenant's probes have reported, per (provider, window_kind).

Mounted under the tenant slug like every other org-scoped surface (see
`config/urls.py`), so `HasTenantAccess` answers 404 -- never 403 -- for a
tenant the caller cannot see, before this view ever runs. That is also what
gives this route to `backend/tests/test_tenant_isolation.py`'s automatic
sweep for free: it discovers every route whose pattern contains
`tenant_slug`, so this one is covered the moment it exists.
"""

from __future__ import annotations

from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasTenantAccess
from quota import queries
from quota.serializers import QuotaResponseSerializer


class QuotaView(APIView):
    """Read-only, open to any member -- the same reasoning as
    `PolicyView`'s GET and `ConnectorListView`'s: someone whose "how close
    to the cap are we" number looks wrong deserves to see it without asking
    an admin. There is nothing here to write; the only producer of this
    table is the ingest-key-authenticated probe endpoint."""

    permission_classes = [HasTenantAccess]
    throttle_scope = "analytics"

    @extend_schema(responses=QuotaResponseSerializer)
    def get(self, request, **kwargs):
        snapshots = queries.latest_snapshots(str(request.tenant.pk))
        return Response({"snapshots": snapshots})
