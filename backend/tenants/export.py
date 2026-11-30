"""Data portability: one developer's own measured data, as JSON.

Built directly on `analytics.queries.DEVELOPER_SUMMARY_SELF` -- the same
query the GDPR self-access carve-out in `Scope.self_access_allowed` already
uses -- rather than `developer_summary()` itself: that function's
`individuals_allowed` branch would return the *whole* team-scoped roster
under an `INDIVIDUAL` policy, which is exactly the wrong shape for "export
only this one person's data". Calling the self-only query directly is what
guarantees an export can never contain a colleague's row.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from django.http import StreamingHttpResponse

from analytics.guard import TenantQuery
from analytics.queries import DEVELOPER_SUMMARY_SELF, Metric
from ingest.models import Session as IngestSession

# Matches `DataPolicy.fact_retention_days`' ceiling (tenants/retention.py) --
# exporting a window longer than what the fact store can possibly hold would
# silently promise data that was never there to promise.
EXPORT_WINDOW_DAYS = 400


def _usage_summary(tenant_id: str, developer_id: str, *, today: date | None = None) -> dict | None:
    end = today or date.today()
    start = end - timedelta(days=EXPORT_WINDOW_DAYS)
    rows = TenantQuery(tenant_id).run(
        DEVELOPER_SUMMARY_SELF,
        {"start": start, "end": end, "self_developer_id": developer_id},
    )
    if not rows:
        return None
    row = rows[0]
    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "sessions": row["sessions"],
        "requests": row["requests"],
        "cost": Metric(row["cost_usd_micros"], "usd_micros", estimated=True).as_dict(),
        "input_tokens": Metric(row["input_tokens"], "tokens").as_dict(),
        "output_tokens": Metric(row["output_tokens"], "tokens").as_dict(),
        "cache_read_tokens": Metric(row["cache_read_tokens"], "tokens").as_dict(),
    }


def _sessions(tenant, developer) -> list[dict]:
    sessions = IngestSession.objects.filter(tenant=tenant, developer=developer).prefetch_related(
        "intervals"
    )
    return [
        {
            "session_id": session.session_id,
            "tool": session.tool,
            "started_at": session.started_at.isoformat(),
            "last_seen_at": session.last_seen_at.isoformat(),
            "ended_at": session.ended_at.isoformat() if session.ended_at else None,
            "intervals": [
                {
                    "repo_key": interval.repo_key,
                    "branch": interval.branch,
                    "valid_from": interval.valid_from.isoformat(),
                    "valid_to": interval.valid_to.isoformat() if interval.valid_to else None,
                }
                for interval in session.intervals.all()
            ],
        }
        for session in sessions
    ]


def build_export(tenant, developer) -> dict:
    return {
        "developer_id": developer.pk,
        "display_name": developer.display_name,
        "team_external_id": developer.team.external_id if developer.team_id else None,
        "usage_summary": _usage_summary(str(tenant.pk), str(developer.pk)),
        "sessions": _sessions(tenant, developer),
    }


def stream_export(tenant, developer) -> StreamingHttpResponse:
    """`StreamingHttpResponse` rather than a plain `Response`: this is a
    file download, not a page a browser renders, and a future export that
    grows past what fits comfortably in memory (a very active account's
    full session history) should not require rewriting the response shape.
    One chunk today is enough for what this actually returns; the interface
    is already the one that scales.
    """
    payload = build_export(tenant, developer)

    def _chunks():
        yield json.dumps(payload, default=str, indent=2)

    response = StreamingHttpResponse(_chunks(), content_type="application/json")
    response["Content-Disposition"] = f'attachment; filename="developer-{developer.pk}-export.json"'
    return response
