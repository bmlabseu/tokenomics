"""Tenant-scoped connector routes, mounted under `/api/v1/orgs/{tenant_slug}/`."""

from __future__ import annotations

from django.urls import path

from connectors import views

urlpatterns = [
    path("settings/connectors", views.ConnectorListView.as_view(), name="connectors"),
    # Must precede `<str:provider>` below -- otherwise "reconciliation" is
    # captured as a provider name and this route is never reached.
    path(
        "settings/connectors/reconciliation",
        views.ReconciliationView.as_view(),
        name="connectors-reconciliation",
    ),
    path(
        "settings/connectors/<str:provider>",
        views.ConnectorDetailView.as_view(),
        name="connector-detail",
    ),
    path(
        "connectors/<str:provider>/probe",
        views.ConnectorProbeView.as_view(),
        name="connector-probe",
    ),
]
