"""FOCUS endpoints, tenant-scoped by path like the rest of the product API."""

from django.urls import path

from focus import views

urlpatterns = [
    path("focus", views.FocusView.as_view(), name="focus"),
    path("focus/export", views.FocusExportView.as_view(), name="focus-export"),
]
