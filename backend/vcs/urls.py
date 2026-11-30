"""Tenant-scoped code-host connection endpoints. Mounted under the slug in
`config/urls.py`, right after `tenants.urls` -- the callback endpoints that
GitHub and GitLab themselves call live outside the slug instead, in
`vcs.callback_urls`."""

from django.urls import path

from vcs import views

urlpatterns = [
    path("installations", views.InstallationListCreateView.as_view(), name="installations"),
    path(
        "installations/providers",
        views.ProviderDescriptorsView.as_view(),
        name="installation-providers",
    ),
    path(
        "installations/github/start",
        views.GithubInstallStartView.as_view(),
        name="installation-github-start",
    ),
    path(
        "installations/gitlab/start",
        views.GitlabInstallStartView.as_view(),
        name="installation-gitlab-start",
    ),
    path(
        "installations/<int:installation_id>",
        views.InstallationDetailView.as_view(),
        name="installation-detail",
    ),
    path(
        "installations/<int:installation_id>/repositories",
        views.InstallationRepositoriesView.as_view(),
        name="installation-repositories",
    ),
    path(
        "installations/<int:installation_id>/rotate-secret",
        views.RotateWebhookSecretView.as_view(),
        name="installation-rotate-secret",
    ),
]
