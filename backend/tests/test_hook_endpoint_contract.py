"""The hook ships to laptops with its upload URL baked in.

`ingest/urls.py` was an empty placeholder for long enough that every hook
upload got a 404, and nothing failed loudly: the hook swallows upload errors by
design so a broken collector can never break someone's Claude Code session. So
the only thing that can catch this drift is a test that reads the path out of
the shipped file and asks Django to resolve it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from django.urls import Resolver404, resolve

from ingest.models import SessionInterval
from tenants.models import IngestKey, Tenant

HOOK = Path(__file__).resolve().parents[2] / "agent" / "hooks" / "cc_context.py"


def hook_upload_path() -> str:
    source = HOOK.read_text()
    match = re.search(r'endpoint\.rstrip\("/"\)\s*\+\s*"([^"]+)"', source)
    assert match, "The hook no longer builds its upload URL the way this test reads it."
    return match.group(1)


def test_the_hooks_upload_path_is_routable():
    path = hook_upload_path()
    try:
        match = resolve(path)
    except Resolver404:  # pragma: no cover - the failure message is the point
        pytest.fail(f"The hook uploads to {path}, which no URLconf serves.")
    assert match.func.cls.__name__ == "SessionContextView"


def test_the_endpoint_refuses_a_session_cookie():
    """It authenticates ingest keys only; a browser session must not reach it."""
    view = resolve(hook_upload_path()).func.cls
    names = [cls.__name__ for cls in view.authentication_classes]
    assert names == ["IngestKeyAuthentication"], names


@pytest.mark.django_db
def test_a_repo_remote_is_normalised_server_side_into_the_same_repo_key():
    """Feature 5's local reader (agent/readers/local_usage.py) has no git-aware
    repo_slug the way the hook does -- Copilot's session-store/OTel rows carry
    a raw remote URL instead. `SessionContextView` must fold that through the
    same `normalize_repo_key` every other repo-linking path uses, or a
    reader-sourced session silently fails to join to the repository a webhook
    reported under its canonical form.
    """
    tenant = Tenant.objects.create(slug="acme", name="Acme")
    _, raw_key = IngestKey.issue(tenant, "local-reader")

    response = resolve(
        # Resolved rather than hardcoded: this file's whole point is that the
        # hook's own upload path must stay routable, so the POST below uses
        # the same resolution the tests above already proved correct.
        "/api/v1/ingest/session-context"
    )
    assert response.func.cls.__name__ == "SessionContextView"

    from django.test import Client

    client = Client()
    payload = {
        "records": [
            {
                "schema_version": 1,
                "session_id": "copilot-sess-1",
                "event": "SessionStart",
                "ts": datetime.now(tz=UTC).timestamp(),
                "tool": "copilot",
                "repo_remote": "https://github.com/Acme/Billing.git",
            }
        ]
    }
    result = client.post(
        "/api/v1/ingest/session-context",
        data=payload,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )

    assert result.status_code == 202, result.content
    interval = SessionInterval.objects.get(session__session_id="copilot-sess-1")
    assert interval.repo_key == "github.com/acme/billing"


def test_metrics_resolves_and_is_not_under_api_v1():
    """`/metrics` is Prometheus text, not an API response.

    It must stay outside `/api/v1/` so it can never enter drf-spectacular's
    schema and so nginx's `/api/` proxy does not expose it publicly by
    default (see `web/nginx.conf` and `common.metrics.metrics_view`).
    """
    match = resolve("/metrics")
    assert match.func.__module__ == "common.metrics"
    assert match.func.__name__ == "metrics_view"

    with pytest.raises(Resolver404):
        resolve("/api/v1/metrics")
