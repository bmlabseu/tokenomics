"""Diagnosing a developer's first minutes.

Every failure mode here is silent by design -- Claude Code drops telemetry on an
export error without saying so -- which makes the diagnosis the product's job.
So each check returns a hint, not a boolean.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.utils import timezone

from analytics.guard import TenantQuery
from ingest.models import Session, SessionInterval
from tenants.models import DeveloperIdentity

logger = logging.getLogger(__name__)

WINDOW_HOURS = 24
POLL_AFTER_SECONDS = 5

_LOGS = """
SELECT max(ts) AS last_seen
FROM event_raw
WHERE tenant_id = {tenant_id:String}
  AND ts >= subtractHours(now(), {hours:UInt32})
"""

_METRICS = """
SELECT max(ts) AS last_seen
FROM metric_raw
WHERE tenant_id = {tenant_id:String}
  AND ts >= subtractHours(now(), {hours:UInt32})
"""

_MINE = """
SELECT max(ts) AS last_seen
FROM event_raw
WHERE tenant_id = {tenant_id:String}
  AND ts >= subtractHours(now(), {hours:UInt32})
  AND lower(user_email) = {email:String}
"""


@dataclass
class Check:
    id: str
    label: str
    ok: bool
    last_seen: object = None
    hint: str = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "ok": self.ok,
            "last_seen": self.last_seen.isoformat() if self.last_seen else None,
            "hint": self.hint,
        }


def run(tenant, user) -> dict:
    checks = [
        _otlp_logs(tenant),
        _otlp_metrics(tenant),
        _hook_records(tenant),
        _repo_resolved(tenant),
        _identity_matched(tenant, user),
    ]

    if not any(check.ok for check in checks):
        status = "waiting"
    elif all(check.ok for check in checks):
        status = "ok"
    else:
        status = "partial"

    return {
        "status": status,
        "window_hours": WINDOW_HOURS,
        "poll_after_seconds": POLL_AFTER_SECONDS,
        "checks": [check.as_dict() for check in checks],
    }


def _otlp_logs(tenant) -> Check:
    last_seen, error = _last_seen(tenant, _LOGS)
    if error:
        return Check("otlp_logs", "OTLP logs received", False, hint=error)
    if last_seen:
        return Check("otlp_logs", "OTLP logs received", True, last_seen)
    return Check(
        "otlp_logs",
        "OTLP logs received",
        False,
        hint=(
            "No log records yet. Check that CLAUDE_CODE_ENABLE_TELEMETRY=1 and "
            "OTEL_LOGS_EXPORTER=otlp are set, that the endpoint and Authorization header match "
            "the snippet, and that the approval dialog was accepted. Logs export every 20s."
        ),
    )


def _otlp_metrics(tenant) -> Check:
    last_seen, error = _last_seen(tenant, _METRICS)
    if error:
        return Check("otlp_metrics", "OTLP metrics received", False, hint=error)
    if last_seen:
        return Check("otlp_metrics", "OTLP metrics received", True, last_seen)
    return Check(
        "otlp_metrics",
        "OTLP metrics received",
        False,
        hint=(
            "No metric points yet. Metrics and logs are separate exporters: logs arriving without "
            "metrics usually means OTEL_METRICS_EXPORTER is unset. They export every 30s."
        ),
    )


def _hook_records(tenant) -> Check:
    session = Session.objects.filter(tenant=tenant).order_by("-last_seen_at").first()
    if session:
        return Check("hook_records", "Git context hook reporting", True, session.last_seen_at)
    return Check(
        "hook_records",
        "Git context hook reporting",
        False,
        hint=(
            "No hook records. The hook is what carries repository and branch; without it spend "
            "cannot be placed on a pull request. Confirm the hooks block is present and that "
            "python3 resolves on this machine."
        ),
    )


def _repo_resolved(tenant) -> Check:
    since = timezone.now() - timedelta(hours=WINDOW_HOURS)
    interval = (
        SessionInterval.objects.filter(tenant=tenant, valid_from__gte=since)
        .exclude(repo_key="")
        .order_by("-valid_from")
        .first()
    )
    if interval:
        return Check("repo_resolved", "Repository resolved", True, interval.valid_from)
    return Check(
        "repo_resolved",
        "Repository resolved",
        False,
        hint=(
            "The hook reported no repository. Start Claude Code from inside a git working tree; "
            "a repo with no remote is identified by its root commit instead."
        ),
    )


def _identity_matched(tenant, user) -> Check:
    email = user.email.lower()

    identity = DeveloperIdentity.objects.filter(tenant=tenant, value__iexact=email).first()
    if identity:
        return Check("identity_matched", "Your telemetry recognised", True)

    last_seen, error = _last_seen(tenant, _MINE, email=email)
    if error:
        return Check("identity_matched", "Your telemetry recognised", False, hint=error)
    if last_seen:
        return Check("identity_matched", "Your telemetry recognised", True, last_seen)

    return Check(
        "identity_matched",
        "Your telemetry recognised",
        False,
        hint=(
            f"Telemetry may be arriving for your organisation, but nothing under {email}. "
            "Claude Code reports the address you signed in to Claude with, which is often not "
            "your Tokenomics login. An admin can link the two on the identity page."
        ),
    )


def _last_seen(tenant, sql: str, **params) -> tuple[object, str]:
    """(last_seen, error hint). A dependency being down is a hint, not a 500."""
    try:
        rows = TenantQuery(tenant.pk).run(sql, {"hours": WINDOW_HOURS, **params})
    except Exception:
        logger.warning("Onboarding verify could not query ClickHouse", exc_info=True)
        return None, "We could not reach the telemetry store just now. Try again in a moment."

    last_seen = rows[0].get("last_seen") if rows else None
    # ClickHouse returns the epoch for max() over an empty set.
    if last_seen and getattr(last_seen, "year", 0) > 1970:
        return last_seen, ""
    return None, ""
