"""Tenant-scoped onboarding endpoints."""

from django.urls import path

from onboarding import views

urlpatterns = [
    path("setup", views.SetupView.as_view(), name="onboarding-setup"),
    path("verify", views.VerifyView.as_view(), name="onboarding-verify"),
    path("key", views.KeyView.as_view(), name="onboarding-key"),
]
