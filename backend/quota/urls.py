"""Mounted under `orgs/<slug>/`, alongside `analytics.urls` and `focus.urls`."""

from django.urls import path

from quota import views

urlpatterns = [
    path("quota", views.QuotaView.as_view(), name="quota"),
]
