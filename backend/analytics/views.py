"""Read-only analytics API.

Deliberately not ViewSets. There are no Django models behind these endpoints --
the facts are in ClickHouse -- so a router and ModelSerializer would buy nothing
and obscure that every response is the result of one analytical query.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from django.http import Http404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from accounts.permissions import CanReadAnalytics, HasTenantAccess, IsTenantOwner
from analytics import agents, detail, pull_requests, queries, sessions, spend
from analytics import serializers as out
from analytics.queries import suppressed as suppressed_metric
from attribution import close as close_module
from attribution import periods
from attribution.models import AttributionRuleSet, ClosedPeriod, PeriodClosed, Restatement
from audit.record import Action, record
from ingest.models import Session as IngestSession
from ingest.models import SessionInterval

# The keys `session_panel`'s `tokens` envelope always carries. Mirrored here
# (rather than imported from `analytics.sessions`, which this view must not
# modify) so the suppressed shape below has the same keys as the real one.
_SESSION_TOKEN_KEYS = ("uncached_input", "cache_read", "cache_write", "output", "reasoning")

MAX_RANGE_DAYS = 400
MAX_BUCKETS = 400
# A dashboard panel, not an export -- see PullRequestListView's `offset` param
# for the equivalent bound on that list.
MAX_SESSION_LIMIT = 200
DEFAULT_SESSION_LIMIT = 50


class WindowParams(serializers.Serializer):
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    # A CFO's "yesterday" is not UTC's. Bucketing happens server-side in this
    # timezone so the chart never re-buckets in the browser.
    tz = serializers.CharField(required=False, max_length=64)
    granularity = serializers.ChoiceField(choices=["hour", "day", "week", "month"], required=False)

    def validate(self, attrs):
        attrs.setdefault("end", date.today())
        attrs.setdefault("start", attrs["end"] - timedelta(days=30))

        if attrs["start"] > attrs["end"]:
            raise serializers.ValidationError("start must not be after end")

        span = (attrs["end"] - attrs["start"]).days
        if span > MAX_RANGE_DAYS:
            raise serializers.ValidationError(f"Range exceeds {MAX_RANGE_DAYS} days")

        granularity = attrs.get("granularity")
        if granularity:
            buckets = {"hour": span * 24, "day": span, "week": span // 7, "month": span // 30}
            if buckets[granularity] > MAX_BUCKETS:
                # Hourly buckets over 400 days is 9,600 points to a browser.
                raise serializers.ValidationError(
                    f"'{granularity}' granularity produces too many buckets for this range"
                )
        return attrs


class TenantScopedView(APIView):
    """Binds every query to the caller's tenant and their reporting scope.

    Tenant comes from the URL path, resolved against the caller's memberships by
    `HasTenantAccess`. There is no `?tenant=` parameter anywhere -- an endpoint
    that accepts one is a typo away from being an IDOR.
    """

    permission_classes = [HasTenantAccess, CanReadAnalytics]
    throttle_scope = "analytics"

    def window(self, request) -> tuple[queries.Window, queries.Scope]:
        params = WindowParams(data=request.query_params)
        params.is_valid(raise_exception=True)

        tenant = request.tenant
        membership = request.membership

        scope = queries.Scope(
            policy=tenant.policy,
            # A read API key has no person behind it, so it gets the least
            # resolving power any membership could have.
            role=membership.role if membership else Role.BILLING,
            team_id=membership.scoped_team_id if membership else None,
            # The GDPR self-access carve-out: a member whose login account is
            # linked to a measured developer may always see their own row.
            self_developer_id=(
                str(membership.user.developer_id)
                if membership is not None and membership.user.developer_id is not None
                else None
            ),
        )
        window = queries.Window(
            tenant_id=str(tenant.pk),
            start=params.validated_data["start"],
            end=params.validated_data["end"],
            tz=params.validated_data.get("tz") or "UTC",
        )
        return window, scope


@extend_schema(responses=out.OverviewSerializer)
class OverviewView(TenantScopedView):
    @staticmethod
    def _spend(window) -> dict:
        metered, seat_covered = queries.org_cost_split(window)
        return spend.actual_spend(
            window.tenant_id,
            window.start,
            window.end,
            metered_micros=metered,
            seat_covered_micros=seat_covered,
        )

    def get(self, request, **kwargs):
        window, scope = self.window(request)
        return Response(
            {
                "coverage": queries.coverage(window),
                "spend": self._spend(window),
                "tokens": queries.total_tokens(window),
                "teams": queries.team_summary(window, scope),
            }
        )


@extend_schema(responses=out.DeveloperListSerializer)
class DeveloperListView(TenantScopedView):
    """Per-developer spend.

    Returns an explicit policy state rather than an empty list when individual
    reporting is disabled -- an empty list reads as "no data", which is a
    different and misleading claim.
    """

    def get(self, request, **kwargs):
        window, scope = self.window(request)

        if not scope.individuals_allowed:
            return Response(
                {
                    "granularity": "team_only",
                    "results": [],
                    "suppressed": True,
                    "reason": "individual_reporting_disabled",
                    "detail": (
                        "Individual developer reporting is disabled by this organisation's "
                        "data policy. Team-level rollups are available."
                    ),
                }
            )

        return Response(
            {
                "granularity": "individual",
                "results": queries.developer_summary(window, scope),
                "suppressed": False,
                # Developers who objected to individual reporting and are
                # therefore absent from the rows above. Their spend is still in
                # every organisation-level total; naming the count is what stops
                # a shorter list than the org has people reading as a bug.
                "withheld": len(queries.withheld_developer_ids(window.tenant_id)),
            }
        )


class SeatListView(TenantScopedView):
    """Which seats earned their money, and which did not.

    `actual_spend` already answers that for the organisation as a whole. It
    cannot answer "which ones", which is the question anybody holding the
    number actually has -- and the seat worth reclaiming is the one the org
    total hides, because one heavy user's surplus cancels a colleague's unused
    seat inside a single figure.

    The organisation's idle total is returned whatever the policy says. It
    names nobody, it is what reconciles against the invoice, and a tenant on
    team-only reporting is exactly the tenant most entitled to know how much
    seat money went unused without being told whose.
    """

    def get(self, request, **kwargs):
        window, scope = self.window(request)
        ledger = spend.seat_ledger(
            window.tenant_id,
            window.start,
            window.end,
            queries.seat_covered_by_developer(window),
        )

        body = {
            "idle_micros": ledger.idle_micros,
            "withheld_seats": ledger.withheld_seats,
            "unpriced_plans": list(ledger.unpriced_plans),
            "seat_count": len(ledger.seats) + ledger.withheld_seats,
        }

        if not scope.individuals_allowed:
            # An empty list would read as "no seats", which is a different and
            # misleading claim -- the same distinction DeveloperListView draws.
            return Response(
                {
                    **body,
                    "granularity": "team_only",
                    "results": [],
                    "suppressed": True,
                    "reason": "individual_reporting_disabled",
                    "detail": (
                        "Individual developer reporting is disabled by this organisation's "
                        "data policy, so seats are not listed. The idle total covers every "
                        "seat and names nobody."
                    ),
                }
            )

        return Response(
            {
                **body,
                "granularity": "individual",
                "suppressed": False,
                "results": [
                    {
                        "developer_id": seat.developer_id,
                        "display_name": seat.display_name,
                        "plans": list(seat.plans),
                        "months": seat.months,
                        "seat_micros": seat.seat_micros,
                        "at_api_rates_micros": seat.at_api_rates_micros,
                        "idle_micros": seat.idle_micros,
                        "verdict": seat.verdict,
                    }
                    for seat in ledger.seats
                ],
            }
        )


@extend_schema(responses=out.TeamListSerializer)
class TeamListView(TenantScopedView):
    def get(self, request, **kwargs):
        window, scope = self.window(request)
        return Response(
            {
                "results": queries.team_summary(window, scope),
                "min_group_size": scope.min_group,
            }
        )


@extend_schema(responses=out.AgentListSerializer)
class AgentListView(TenantScopedView):
    """Production-agent spend: the other subject in `docs/subject-model.md`.

    No `min_group_size` in this response and no policy-suppressed state, on
    purpose -- see `analytics.agents`'s module docstring. This is the only
    list view in this file that does not consult `Scope` for that reason.
    """

    def get(self, request, **kwargs):
        window, _scope = self.window(request)
        return Response(
            {
                "results": agents.agent_summary(
                    window,
                    environment=request.query_params.get("environment") or None,
                    team=request.query_params.get("team") or None,
                )
            }
        )


@extend_schema(responses=out.PullRequestListSerializer)
class PullRequestListView(TenantScopedView):
    """The headline view.

    `coverage` is part of the response contract, not an optional extra: a per-PR
    breakdown is only honest next to the share of spend that could not be placed
    on any PR at all.
    """

    def get(self, request, **kwargs):
        window, scope = self.window(request)
        try:
            offset = max(0, int(request.query_params.get("offset", 0)))
        except ValueError:
            offset = 0

        page = pull_requests.list_rows(
            window,
            scope,
            repo_key=request.query_params.get("repo", ""),
            offset=offset,
        )
        return Response({**page, "coverage": queries.coverage(window)})


@extend_schema(responses=out.RepositoryListSerializer)
class RepositoryListView(TenantScopedView):
    """Spend per repository and developer, across every branch.

    The per-PR page answers "what did this change cost". This answers "where is
    the time going", which is the question asked first and which a PR-only
    breakdown cannot answer: most agent work never reaches a pull request.
    """

    def get(self, request, **kwargs):
        window, scope = self.window(request)
        return Response({"results": queries.repository_summary(window, scope)})


@extend_schema(responses=out.SubjectDetailSerializer)
class RepositoryDetailView(TenantScopedView):
    """Who worked on a repository, with what, and what it cost."""

    def get(self, request, repo_key: str, **kwargs):
        window, scope = self.window(request)
        payload = detail.repository_detail(window, scope, repo_key)
        payload["ai_files"] = detail.ai_file_share(scope, window.tenant_id, repo_key)
        payload["ai_lines"] = detail.ai_line_share(scope, window.tenant_id, repo_key)
        return Response(payload)


@extend_schema(responses=out.SubjectDetailSerializer)
class PullRequestDetailView(TenantScopedView):
    def get(self, request, repo_key: str, number: int, **kwargs):
        window, scope = self.window(request)
        payload = detail.pull_request_detail(window, scope, repo_key, int(number))
        payload["ai_files"] = detail.ai_file_share(scope, window.tenant_id, repo_key, int(number))
        payload["ai_lines"] = detail.ai_line_share(scope, window.tenant_id, repo_key, int(number))
        return Response(payload)


@extend_schema(responses=out.SessionListSerializer)
class SessionListView(TenantScopedView):
    """The sessions a subject (developer or repository) ran, newest-ended first.

    Every row names exactly one developer, so this follows the same access
    rule as `SessionDetailView` rather than the group-size floor the
    aggregate list views use -- there is no aggregate to fall back to for a
    single session the way there is for a repository or team. A caller sees
    (a) every session when `Scope.individuals_allowed`, or (b) only their own
    (`Scope.self_access_allowed`, matched against `developer_id`) otherwise.
    An explicit `developer_id` naming someone else under a team-only policy,
    or a caller with no resolved self-developer at all, gets the same
    suppressed shape `SessionDetailView` and `detail._assemble(named=False)`
    return -- never a 403 (CLAUDE.md invariant 3): a foreign tenant slug is a
    404 via `HasTenantAccess`, covered by `test_tenant_isolation.py`'s sweep.
    """

    @staticmethod
    def _suppressed() -> Response:
        return Response(
            {
                "sessions": [],
                "suppressed": True,
                "reason": "individual_reporting_disabled",
            }
        )

    def get(self, request, **kwargs):
        window, scope = self.window(request)

        requested_developer_id = request.query_params.get("developer_id") or None
        repo_key = request.query_params.get("repo_key") or None
        try:
            limit = int(request.query_params.get("limit", DEFAULT_SESSION_LIMIT))
        except ValueError:
            limit = DEFAULT_SESSION_LIMIT
        limit = max(1, min(limit, MAX_SESSION_LIMIT))

        pr_number = None
        raw_pr_number = request.query_params.get("pr_number")
        if raw_pr_number:
            try:
                pr_number = int(raw_pr_number)
            except ValueError:
                raise serializers.ValidationError("pr_number must be an integer") from None

        if scope.individuals_allowed:
            effective_developer_id = requested_developer_id
        else:
            # A named filter that is not the caller's own row is refused
            # outright, whatever `self_access_allowed` says about the caller's
            # own data -- naming someone else is exactly what team-only
            # forbids. No filter at all defaults to "my own sessions", the
            # same self-access carve-out `SessionDetailView` applies; a
            # caller with no resolved self-developer has no "own" to default
            # to, so that also falls through to suppressed.
            if requested_developer_id is not None:
                if (
                    not scope.self_access_allowed
                    or requested_developer_id != scope.self_developer_id
                ):
                    return self._suppressed()
                effective_developer_id = requested_developer_id
            elif scope.self_access_allowed:
                effective_developer_id = scope.self_developer_id
            else:
                return self._suppressed()

        results = sessions.session_list(
            window.tenant_id,
            developer_id=effective_developer_id,
            repo_key=repo_key,
            pr_number=pr_number,
            since=window.start,
            until=window.end,
            limit=limit,
        )
        return Response({"sessions": results, "suppressed": False})


def _suppress_session_panel(panel: dict) -> dict:
    """Zero every per-session figure without changing the response's shape.

    Unlike repository/PR detail, there is no aggregate to fall back to here: a
    session belongs to exactly one developer, so naming a *number* on someone
    else's session is exactly what an INDIVIDUAL-only policy forbids -- there
    is nobody else's activity to blend it into. `tool`/`models`/`started_at`/
    `ended_at` are left alone, mirroring how `detail._subject_totals` keeps
    the model list even in its team-only branch: they are categorical facts
    about the run, not a number attributable to a person.

    `timeline` is dropped rather than zeroed entry-by-entry: its entries carry
    bare ints and tool names, not `Metric` envelopes, so there is no
    `suppressed` flag to set on them -- the only way to withhold them is to
    not send them.
    """
    suppressed_panel: dict = {
        "tool": panel["tool"],
        "models": panel["models"],
        "started_at": panel["started_at"],
        "ended_at": panel["ended_at"],
        "turns": suppressed_metric("count").as_dict(),
        "steps": suppressed_metric("count").as_dict(),
        "requests": suppressed_metric("count").as_dict(),
        "llm_ms": suppressed_metric("ms").as_dict(),
        "tool_ms": suppressed_metric("ms").as_dict(),
        "tokens": {key: suppressed_metric("tokens").as_dict() for key in _SESSION_TOKEN_KEYS},
        "timeline": [],
    }
    if "ttft_ms" in panel:
        suppressed_panel["ttft_ms"] = suppressed_metric("ms").as_dict()
    if "decode_ms" in panel:
        suppressed_panel["decode_ms"] = suppressed_metric("ms").as_dict()
    if "context" in panel:
        suppressed_panel["context"] = {
            "window": suppressed_metric("tokens").as_dict(),
            "pressure_tokens": suppressed_metric("tokens").as_dict(),
        }
    return suppressed_panel


@extend_schema(responses=out.SessionPanelSerializer)
class SessionDetailView(TenantScopedView):
    """The per-session stats strip: turns, steps, timing, tokens, context, timeline.

    Access is narrower than the window-based endpoints above, because a
    session belongs to exactly one developer: gated by the GDPR self-access
    carve-out (`Scope.self_access_allowed`, checked against the session's own
    developer) OR the same INDIVIDUAL-policy role check every other
    per-person view uses (`Scope.individuals_allowed`). Anyone else in the
    tenant gets the panel shape back with every figure suppressed, never a
    403 -- see `detail._assemble(named=False)` for the same convention on
    repository and PR detail. An unknown session id, or one belonging to a
    different tenant, is a 404: CLAUDE.md invariant 3 forbids a 403 that
    would confirm the session exists.
    """

    def get(self, request, session_id: str, **kwargs):
        window, scope = self.window(request)

        panel = sessions.session_panel(window.tenant_id, session_id)
        if panel is None:
            raise Http404

        # `session_panel` deliberately carries no developer_id -- its own
        # docstring says access control is "a role/self-access decision made
        # at the view layer, decided later". This is that later: resolved
        # from the hook-side Postgres record instead. A session with no
        # Postgres row (observed only via OTLP, never through the hook)
        # resolves to None here, so self-access cannot be proven for it and
        # only `individuals_allowed` can unlock it.
        session_developer_id = (
            IngestSession.objects.filter(tenant_id=window.tenant_id, session_id=session_id)
            .values_list("developer_id", flat=True)
            .first()
        )
        is_own = (
            scope.self_access_allowed
            and session_developer_id is not None
            and str(session_developer_id) == scope.self_developer_id
        )

        # Best-effort: a session with no interval yet (or none ever mirrored)
        # simply carries no repo/branch, same as the ClickHouse side reports
        # `None` for a figure it never measured.
        interval = (
            SessionInterval.objects.filter(
                tenant_id=window.tenant_id, session__session_id=session_id
            )
            .order_by("-valid_from")
            .values("repo_key", "branch")
            .first()
        )

        body = {
            "session_id": session_id,
            "repo_key": interval["repo_key"] if interval else None,
            "branch": interval["branch"] if interval else None,
        }

        if is_own or scope.individuals_allowed:
            body.update(panel)
            body["suppressed"] = False
        else:
            body.update(_suppress_session_panel(panel))
            body["suppressed"] = True
            body["reason"] = "individual_reporting_disabled"

        return Response(body)


@extend_schema(responses=out.CoverageSerializer)
class CoverageView(TenantScopedView):
    def get(self, request, **kwargs):
        window, _ = self.window(request)
        return Response(queries.coverage(window))


@extend_schema(responses=out.ToolAcceptanceSerializer)
class ToolAcceptanceView(TenantScopedView):
    def get(self, request, **kwargs):
        window, _ = self.window(request)
        return Response({"results": queries.tool_acceptance(window)})


@extend_schema(responses=out.CostOverTimeSerializer)
class CostOverTimeView(TenantScopedView):
    """Bucketed spend for the hero chart.

    Exists because every other rollup collapses the window to one row, which
    left the SPA reconstructing a time series from the FOCUS export -- the only
    other surface carrying a per-charge date.
    """

    def get(self, request, **kwargs):
        window, _ = self.window(request)
        params = WindowParams(data=request.query_params)
        params.is_valid(raise_exception=True)

        group_by = request.query_params.get("group_by", "model")
        try:
            return Response(
                queries.cost_over_time(
                    window,
                    granularity=params.validated_data.get("granularity") or "day",
                    group_by=group_by,
                )
            )
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


@extend_schema(responses=out.ModelCompareSerializer)
class ModelCompareView(TenantScopedView):
    """Per-model spend and behaviour, compared across every model this tenant
    actually ran in the window.

    Model grain, not developer grain: `queries.model_compare` takes no `Scope`
    at all, because CLAUDE.md is explicit that person-level suppression does
    not apply here -- a model name is not personal data. The floor that keeps
    a model with a handful of requests off the chart is a statistics one, not
    a privacy one, and it is still enforced in SQL, never here.
    """

    def get(self, request, **kwargs):
        window, _scope = self.window(request)
        return Response(queries.model_compare(window))


@extend_schema(responses=out.SpendFlowSerializer)
class SpendFlowView(TenantScopedView):
    """The spend-flow Sankey: person-side model/developer -> repo, agent-side
    service -> model/repo-or-PR.

    Two privacy-separated blocks in one response rather than two endpoints, so
    the SPA can render its two stacked charts from a single window fetch --
    but never merged into one graph server-side or client-side (see
    `queries.spend_flow`'s docstring for why that matters).
    """

    def get(self, request, **kwargs):
        window, scope = self.window(request)
        return Response(queries.spend_flow(window, scope))


# ---------------------------------------------------------------------------
# Monthly close -- README lists "immutable monthly close" as shipped
# architecture; `attribution.periods` and `attribution.close` are the tested
# machinery, and these three endpoints are what finally calls them. Not
# window-scoped like the views above: a close history is the tenant's whole
# timeline, not a date range someone picked on a chart.
# ---------------------------------------------------------------------------


def _check_dict(result: close_module.CloseCheck) -> dict:
    return {
        "open_intervals": result.open_intervals,
        "late_sessions": result.late_sessions,
        "already_closed": result.already_closed,
        "ledger_preview_micros": result.ledger_preview_micros,
    }


def _period_row(closed: ClosedPeriod) -> dict:
    return {
        "period": f"{closed.period:%Y-%m}",
        "closed_at": closed.closed_at,
        "closed_by": closed.closed_by.email if closed.closed_by_id else None,
        "ruleset_version": closed.ruleset_version,
        "row_count": closed.row_count,
        "cost_usd_derived_micros": queries.Metric(
            closed.cost_usd_derived_micros, "usd_micros"
        ).as_dict(),
        "ledger_total_micros": queries.Metric(
            periods.ledger_total_micros(closed), "usd_micros"
        ).as_dict(),
        "restatements": Restatement.objects.filter(closed_period=closed).count(),
    }


def _next_closable_period(tenant) -> date:
    """The earliest period this tenant has not closed yet.

    With nothing closed yet, that is last month -- the same period the beat
    task would first attempt, computed the same way (`close.previous_period`)
    so the Settings panel's preview and the beat task never disagree about
    which month is next.
    """
    last_closed = ClosedPeriod.objects.filter(tenant=tenant).order_by("-period").first()
    if last_closed is None:
        return close_module.previous_period(date.today())
    return periods.next_period(last_closed.period)


class PeriodListView(APIView):
    """`GET periods`: the close history, and what closing the next one would show."""

    permission_classes = [HasTenantAccess, CanReadAnalytics]
    throttle_scope = "analytics"

    @extend_schema(responses=out.PeriodListSerializer)
    def get(self, request, **kwargs):
        tenant = request.tenant
        rows = [
            _period_row(closed)
            for closed in ClosedPeriod.objects.filter(tenant=tenant).order_by("-period")
        ]

        next_period = _next_closable_period(tenant)
        return Response(
            {
                "periods": rows,
                "next_closable": {
                    "period": f"{next_period:%Y-%m}",
                    "check": _check_dict(close_module.check(tenant, next_period)),
                },
            }
        )


class PeriodCloseView(APIView):
    """`POST periods/{period}/close`: dry-run the guard, or sign a month off.

    Owner-only: this is the write that fixes what finance reports, the same
    reasoning `IsTenantOwner` applies to the data policy.
    """

    permission_classes = [HasTenantAccess, IsTenantOwner]
    throttle_scope = "settings_write"

    @extend_schema(request=out.PeriodCloseRequestSerializer, responses=out.PeriodRowSerializer)
    def post(self, request, period: str, **kwargs):
        try:
            parsed = datetime.strptime(period, "%Y-%m").date()
        except ValueError:
            return Response(
                {"detail": "period must be YYYY-MM"}, status=status.HTTP_400_BAD_REQUEST
            )

        params = out.PeriodCloseRequestSerializer(data=request.data)
        params.is_valid(raise_exception=True)

        tenant = request.tenant
        if params.validated_data["dry_run"]:
            return Response(_check_dict(close_module.check(tenant, parsed)))

        closed_by = request.user if getattr(request.user, "pk", None) else None
        try:
            closed = close_module.close(
                tenant, parsed, force=params.validated_data["force"], closed_by=closed_by
            )
        except close_module.CloseRefused as exc:
            return Response(_check_dict(exc.check), status=status.HTTP_409_CONFLICT)
        except PeriodClosed as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)

        record(
            request,
            Action.PERIOD_CLOSED,
            closed,
            after={
                "period": f"{closed.period:%Y-%m}",
                "ruleset_version": closed.ruleset_version,
                "row_count": closed.row_count,
                "cost_usd_derived_micros": closed.cost_usd_derived_micros,
                "fact_digest": closed.fact_digest,
            },
        )
        return Response(_period_row(closed), status=status.HTTP_201_CREATED)


class AttributionRulesView(APIView):
    """`GET attribution/rules`: the ladder in force right now.

    The central claim of the product -- how a dollar was placed on a person and
    a pull request -- made inspectable rather than something a customer has to
    take on faith.
    """

    permission_classes = [HasTenantAccess, CanReadAnalytics]
    throttle_scope = "analytics"

    @extend_schema(responses=out.AttributionRuleSetSerializer)
    def get(self, request, **kwargs):
        ruleset = AttributionRuleSet.effective(request.tenant)
        return Response(
            {
                "version": ruleset.version,
                "effective_from": ruleset.effective_from,
                "note": ruleset.note,
                "rules": [
                    {
                        "position": rule.position,
                        "method": rule.method,
                        "grade": rule.grade,
                        "confidence": rule.confidence,
                    }
                    for rule in ruleset.ordered_rules()
                ],
            }
        )
