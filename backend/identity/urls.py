"""The identity console.

Admin-only, and mounted under the tenant slug like every other org-scoped
surface, so `HasTenantAccess` answers 404 for a tenant the caller cannot see
before any view runs.
"""

from django.urls import path

from identity import views

urlpatterns = [
    path("unresolved", views.UnresolvedListView.as_view(), name="identity-unresolved"),
    path(
        "unresolved/<int:account_id>/confirm",
        views.ConfirmView.as_view(),
        name="identity-confirm",
    ),
    path(
        "accounts/<int:account_id>/link",
        views.UnlinkView.as_view(),
        name="identity-unlink",
    ),
    path("domains", views.DomainListView.as_view(), name="identity-domains"),
    path(
        "domains/<int:domain_id>",
        views.DomainDetailView.as_view(),
        name="identity-domain-detail",
    ),
]
