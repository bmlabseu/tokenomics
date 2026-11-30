"""Webhook receivers. Verify signature, persist raw payload, 202, process async."""

from django.urls import path

from vcs.webhooks import bitbucket, github, gitlab

urlpatterns = [
    path("github", github.receive, name="webhook-github"),
    path("gitlab", gitlab.receive, name="webhook-gitlab"),
    path("bitbucket", bitbucket.receive, name="webhook-bitbucket"),
]
