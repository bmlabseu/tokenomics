"""The audit trail. Mounted under the tenant slug, read-only, admin-gated."""

from django.urls import path

from audit import views

urlpatterns = [
    path("", views.AuditListView.as_view(), name="audit-list"),
]
