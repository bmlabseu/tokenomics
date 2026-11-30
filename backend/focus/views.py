"""The FOCUS dataset over HTTP: one paginated read, one export.

Both go through `focus.queries.FocusQuery`, never `clickhouse_connect`, so the
tenant filter is enforced by the guard rather than by convention here.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.http import HttpResponse
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.response import Response

from accounts.models import Role
from analytics import queries as queries_scope
from analytics.views import TenantScopedView
from focus import columns, export, queries, storage

DEFAULT_RANGE_DAYS = 30


class WindowParams(serializers.Serializer):
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    # Tokens-as-virtual-currency is the other reading FOCUS 1.2 allows. Off by
    # default: Anthropic prices per token in USD, so USD is the honest currency.
    virtual_currency = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        attrs.setdefault("end", date.today())
        attrs.setdefault("start", attrs["end"] - timedelta(days=DEFAULT_RANGE_DAYS))

        if attrs["start"] > attrs["end"]:
            raise serializers.ValidationError("start must not be after end")
        if (attrs["end"] - attrs["start"]).days > queries.MAX_RANGE_DAYS:
            raise serializers.ValidationError(f"Range exceeds {queries.MAX_RANGE_DAYS} days")
        return attrs


class PageParams(WindowParams):
    limit = serializers.IntegerField(
        required=False, min_value=1, max_value=queries.MAX_PAGE_SIZE, default=queries.PAGE_SIZE
    )
    offset = serializers.IntegerField(required=False, min_value=0, default=0)


class ExportParams(WindowParams):
    format = serializers.ChoiceField(choices=sorted(export.FORMATS), default="csv")


class FocusPageSerializer(serializers.Serializer):
    """One page of the FOCUS dataset. Costs are decimals, per the spec."""

    focus_version = serializers.CharField()
    dataset = serializers.CharField()
    schema = serializers.ListField(child=serializers.DictField())
    count = serializers.IntegerField()
    limit = serializers.IntegerField()
    offset = serializers.IntegerField()
    results = serializers.ListField(child=serializers.DictField())


class FocusExportSerializer(serializers.Serializer):
    location = serializers.CharField()
    key = serializers.CharField()
    format = serializers.CharField()
    rows = serializers.IntegerField()
    bytes = serializers.IntegerField()


# What a FOCUS row is: one day, one session, one model, one developer. The
# developer is named in Tags, and even blanked, a per-session row identifies a
# person whenever a session has one owner -- which is always. So there is no
# partial redaction that makes this grain safe; the grain itself is the
# disclosure. Under a policy that forbids individual reporting the only correct
# answer is to not run the query, which is stricter than suppressing in SQL and
# satisfies invariant 8 outright: the rows never leave ClickHouse.
#
# This is a real limitation, not a fix: a TEAM_ONLY tenant currently cannot use
# the FOCUS export at all. Serving them needs an aggregated variant whose grain
# clears min_group_size, which is a schema change rather than a guard.
_SUPPRESSED = {
    "suppressed": True,
    "reason": "individual_reporting_disabled",
    "detail": (
        "The FOCUS dataset reports cost per developer and per session. This "
        "organisation's data policy does not permit individual-level reporting, "
        "so the export is unavailable."
    ),
}


class FocusBaseView(TenantScopedView):
    """Tenant scoping identical to the analytics API.

    Subclassed rather than re-declared so the 404-not-403 rule cannot drift
    between the two surfaces.
    """

    def scope(self, request) -> queries_scope.Scope:
        """The caller's resolving power, from the resolved membership.

        Built the same way the analytics API builds it, so the two surfaces
        cannot disagree about what a policy means.
        """
        membership = request.membership
        return queries_scope.Scope(
            policy=request.tenant.policy,
            # A read API key has no person behind it, so it resolves as little
            # as any membership could.
            role=membership.role if membership else Role.BILLING,
            team_id=membership.scoped_team_id if membership else None,
        )

    def parse(self, request, params_class, data) -> tuple[queries.Window, dict]:
        params = params_class(data=data)
        params.is_valid(raise_exception=True)
        validated = params.validated_data

        window = queries.Window(
            # From the resolved membership, never from a request parameter.
            tenant_id=str(request.tenant.pk),
            start=validated["start"],
            end=validated["end"],
            virtual_currency=validated["virtual_currency"],
        )
        return window, validated


class FocusView(FocusBaseView):
    """One page of FOCUS rows.

    `schema` travels with the data because FOCUS requires the per-column
    metadata alongside it, and a subset dataset is only conformant if the
    consumer can see which columns it got.
    """

    @extend_schema(responses=FocusPageSerializer)
    def get(self, request, **kwargs):
        window, params = self.parse(request, PageParams, request.query_params)
        limit, offset = params["limit"], params["offset"]

        envelope = {
            "focus_version": columns.FOCUS_VERSION,
            "dataset": columns.DATASET,
            "schema": columns.schema(),
            "limit": limit,
            "offset": offset,
        }
        # The schema still travels: a consumer needs to know which dataset it
        # was refused, and an empty page with no explanation reads as "no
        # spend", which is a different and misleading claim.
        scope = self.scope(request)
        if not scope.individuals_allowed or scope.unresolved_team_lead:
            return Response({**envelope, "count": 0, "results": [], **_SUPPRESSED})

        query = queries.FocusQuery(window.tenant_id)
        return Response(
            {
                **envelope,
                "count": query.count(window),
                "results": query.page(window, limit=limit, offset=offset),
            }
        )


class FocusExportView(FocusBaseView):
    """Render a window to CSV or Parquet in object storage."""

    throttle_scope = "export"

    @extend_schema(request=ExportParams, responses=FocusExportSerializer)
    def post(self, request, **kwargs):
        window, params = self.parse(request, ExportParams, request.data)
        fmt = params["format"]

        # Refused outright rather than exported empty: a zero-row CSV in a
        # bucket is indistinguishable from a month with no spend, and this one
        # would be quietly reconciled against by whatever consumes it.
        scope = self.scope(request)
        if not scope.individuals_allowed or scope.unresolved_team_lead:
            return Response(_SUPPRESSED, status=status.HTTP_403_FORBIDDEN)

        if not storage.config().configured:
            # Object storage is optional (docs/deployment.md: "every other
            # feature works with these blank") and FOCUS export was the one
            # exception -- a self-hoster who never set up MinIO or S3 got a
            # bare 503 with no way to get the file at all. `export.render` is
            # the same rendering step `export.run` calls before it ever
            # touches storage, so the bytes here are identical to what a
            # configured deployment would have uploaded; they are just
            # streamed to the caller instead of parked in a bucket.
            return self._render_download(window, fmt)

        try:
            result = export.run(request.tenant.slug, window, fmt)
        except export.ExportTooLarge as exc:
            raise serializers.ValidationError(str(exc)) from exc
        except storage.StorageNotConfigured as exc:
            # Configuration, not a bug: 503 says "not right now" rather than
            # "your request was wrong". Reachable only if storage looked
            # configured a moment ago and then was not (a credential rotated
            # out from under a live process) -- the common case is caught by
            # the `storage.config().configured` check above.
            return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        return Response(
            {
                "location": result.location,
                "key": result.key,
                "format": result.fmt,
                "rows": result.rows,
                "bytes": result.bytes,
                "focus_version": columns.FOCUS_VERSION,
            },
            status=status.HTTP_201_CREATED,
        )

    def _render_download(self, window: queries.Window, fmt: str) -> HttpResponse:
        try:
            body, rows = export.render(window, fmt)
        except export.ExportTooLarge as exc:
            raise serializers.ValidationError(str(exc)) from exc

        _, extension, content_type = export.FORMATS[fmt]
        filename = (
            f"focus-{columns.FOCUS_VERSION}-{window.start:%Y%m%d}-{window.end:%Y%m%d}.{extension}"
        )
        response = HttpResponse(body, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        # A machine caller (the CLI, a script) can read the row count without
        # parsing the body; a browser save-as ignores headers it doesn't ask
        # for, so this costs nothing either way.
        response["X-Focus-Rows"] = str(rows)
        return response
