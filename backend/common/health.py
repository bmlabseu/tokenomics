"""Liveness and readiness.

Liveness answers "is this process alive"; readiness answers "can it serve".
A container orchestrator that restarts on a failed dependency check turns one
slow database into a restart loop, so they are separate endpoints.
"""

from __future__ import annotations

import logging

from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache

from common.version import get_version

logger = logging.getLogger(__name__)


@never_cache
def live(request):
    # The version rides on the liveness probe rather than a dedicated
    # /api/v1/version endpoint: a stranger's first curl already hits this
    # one, and it costs nothing else to answer.
    return JsonResponse({"status": "ok", "version": get_version()})


@never_cache
def ready(request):
    checks = {
        "postgres": _postgres(),
        "redis": _redis(),
        "clickhouse": _clickhouse(),
    }
    healthy = all(check["ok"] for check in checks.values())
    return JsonResponse(
        {"status": "ok" if healthy else "degraded", "checks": checks},
        status=200 if healthy else 503,
    )


def _postgres() -> dict:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}


def _redis() -> dict:
    try:
        from django.core.cache import cache

        cache.set("health", "1", 5)
        return {"ok": cache.get("health") == "1"}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}


def _clickhouse() -> dict:
    try:
        from analytics import guard

        guard._clickhouse().query("SELECT 1")
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
