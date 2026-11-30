"""Mounted at `orgs/<slug>/billing`."""

from django.urls import path

from billing import views

urlpatterns = [
    path("billing", views.BillingView.as_view(), name="billing"),
]
