"""Wire shapes for the installations API.

This surface is configuration, not metrics -- unlike every analytics response,
these are plain JSON with no `{value, unit, attribution, ...}` envelope,
matching `tenants.views.DataPolicySerializer`. No serializer here ever emits
`credentials_encrypted` or `webhook_secret_encrypted`; the plaintext secret is
returned exactly once, from the view that just generated it, through
`WebhookSecretSerializer` alone.
"""

from __future__ import annotations

from rest_framework import serializers

from vcs.models import Installation


class InstallationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    provider = serializers.CharField()
    external_id = serializers.CharField()
    display_name = serializers.CharField()
    created_at = serializers.DateTimeField()
    last_synced_at = serializers.DateTimeField(allow_null=True)
    last_error = serializers.CharField()
    repository_count = serializers.SerializerMethodField()

    def get_repository_count(self, installation: Installation) -> int:
        return installation.repository_set.count()


class InstallationListResponseSerializer(serializers.Serializer):
    installations = InstallationSerializer(many=True)


class InstallationCreateSerializer(serializers.Serializer):
    """The Bitbucket/GitLab token form. GitHub is never created through this
    endpoint -- it only ever arrives through the App install callback, which
    is the one place that can prove the App was actually installed."""

    provider = serializers.ChoiceField(
        choices=[Installation.Provider.GITLAB, Installation.Provider.BITBUCKET]
    )
    # GitLab: a group id or a group/project path. Bitbucket: the workspace slug.
    external_id = serializers.CharField(max_length=100)
    # GitLab: a group or personal access token. Bitbucket: "username:app_password".
    credentials = serializers.CharField(write_only=True, max_length=2000)
    display_name = serializers.CharField(required=False, allow_blank=True, default="")


class WebhookSecretSerializer(serializers.Serializer):
    """Returned exactly once, from `create` and from `rotate-secret` -- never
    from a list or detail read, because there is nothing to decrypt it back
    into after that first response."""

    webhook_secret = serializers.CharField()


class InstallationCreatedSerializer(serializers.Serializer):
    installation = InstallationSerializer()
    webhook_secret = serializers.CharField(allow_null=True)
    webhook_url = serializers.CharField()


class RepositorySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    repo_key = serializers.CharField()
    default_branch = serializers.CharField()
    pull_request_count = serializers.SerializerMethodField()

    def get_pull_request_count(self, repository) -> int:
        return repository.pull_requests.count()


class RepositoryListResponseSerializer(serializers.Serializer):
    repositories = RepositorySerializer(many=True)


class InstallStartResponseSerializer(serializers.Serializer):
    url = serializers.CharField()


class ProviderDescriptorSerializer(serializers.Serializer):
    """What an operator pastes into the provider's own app/webhook settings --
    derived from `PUBLIC_BASE_URL`, never from the request `Host` header,
    which a proxy can rewrite (see `docs/code-hosts.md`)."""

    provider = serializers.CharField()
    webhook_url = serializers.CharField()
    callback_url = serializers.CharField(required=False, allow_blank=True)
    configured = serializers.BooleanField()


class ProviderDescriptorListResponseSerializer(serializers.Serializer):
    providers = ProviderDescriptorSerializer(many=True)
