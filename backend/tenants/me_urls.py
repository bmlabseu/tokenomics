"""`orgs/<slug>/me/...` -- self-service, not under `settings/`: this is data
about the caller themselves, not organisation administration."""

from django.urls import path

from tenants import views

urlpatterns = [
    path("me/export", views.MyExportView.as_view(), name="my-export"),
]
