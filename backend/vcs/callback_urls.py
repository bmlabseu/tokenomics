"""OAuth/App-install callbacks the provider calls directly, never the SPA.

Deliberately not under `api/v1/orgs/<slug>/...`: there is no tenant in this
URL for `TenantMiddleware` to resolve, because GitHub and GitLab redirect the
browser here themselves, straight from their own install/authorise screens.
The tenant instead travels inside the signed `state` the matching start view
minted -- see `vcs.views`'s module docstring.
"""

from django.urls import path

from vcs import views

urlpatterns = [
    path("github/callback", views.GithubCallbackView.as_view(), name="vcs-github-callback"),
    path("gitlab/callback", views.GitlabCallbackView.as_view(), name="vcs-gitlab-callback"),
]
