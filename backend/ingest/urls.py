"""Ingest endpoints. Authenticated by ingest key, never by session cookie."""

from django.urls import path

from ingest import views

urlpatterns = [
    # The git context the Claude Code hook spools and uploads. The path is
    # baked into agent/hooks/cc_context.py, which ships to laptops and is
    # therefore expensive to change: keep it stable.
    path(
        "session-context",
        views.SessionContextView.as_view(),
        name="session-context",
    ),
    # agent/readers/quota_probe.py's upload target. Same bearer ingest key,
    # same throttle scope, a different and much smaller record shape.
    path(
        "quota",
        views.QuotaIngestView.as_view(),
        name="quota-ingest",
    ),
]
