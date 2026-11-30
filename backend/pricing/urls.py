"""Mounted under `orgs/<slug>/settings/` (shared prefix with tenants.urls and
vcs.urls -- this module supplies only its own `vendor-plans` leaf)."""

from django.urls import path

from pricing import views

urlpatterns = [
    path("vendor-plans", views.VendorPlanListView.as_view(), name="vendor-plans-list"),
    # Ahead of the int-converted detail route: "usage" would never match
    # <int:plan_id> anyway, but literal-before-parametrised is the same
    # ordering every other settings urls.py in this codebase uses.
    path("vendor-plans/usage", views.VendorPlanUsageView.as_view(), name="vendor-plans-usage"),
    path(
        "vendor-plans/<int:plan_id>",
        views.VendorPlanDetailView.as_view(),
        name="vendor-plan-detail",
    ),
]
