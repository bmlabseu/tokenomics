"""Connect a code host from the product: list/create/delete installations,
the GitHub App install flow, the GitLab OAuth flow, and the Bitbucket
credential form.

Every write here is admin-gated (`IsTenantAdmin`) -- a credential is exactly
the kind of write `tenants.views` reserves for admins elsewhere (ingest keys,
identity), and a mis-bound installation is a cross-tenant leak, not a
cosmetic mistake. `bind_or_conflict` is what stands between "an admin connects
their org" and "an admin connects someone else's": it is called before any
row is written, on every path that creates an installation.

The GitHub and GitLab callbacks are mounted *outside* the tenant slug
(`config/urls.py`'s `api/v1/vcs/` prefix) because the provider calls them, not
the SPA -- there is no tenant in the URL for `TenantMiddleware` to resolve.
The tenant instead travels inside a signed, time-limited `state` value minted
by the matching `*StartView`, and the callback re-checks that the signed-in
user is still an admin of that exact tenant before writing anything. A
tampered or stale state is a 400, not a 500; a foreign tenant is a 404, never
a 403 (invariant 3).
"""

from __future__ import annotations

import json
from datetime import timedelta
from urllib.parse import urlencode

import httpx
from django.conf import settings
from django.core import signing
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Membership, Role
from accounts.permissions import HasTenantAccess, IsTenantAdmin
from audit.record import Action, record
from tenants.models import Tenant
from vcs import github_app, installations, providers
from vcs.installations import AlreadyBound
from vcs.models import Installation, Repository
from vcs.serializers import (
    InstallationCreatedSerializer,
    InstallationCreateSerializer,
    InstallationListResponseSerializer,
    InstallationSerializer,
    InstallStartResponseSerializer,
    ProviderDescriptorListResponseSerializer,
    ProviderDescriptorSerializer,
    RepositoryListResponseSerializer,
    RepositorySerializer,
    WebhookSecretSerializer,
)
from vcs.tasks import discover_repositories

GITHUB_STATE_SALT = "vcs.github.install"
GITLAB_STATE_SALT = "vcs.gitlab.install"
# Long enough for a slow "authorize this app" screen, short enough that a
# leaked or logged callback URL is worthless within the hour.
STATE_MAX_AGE_SECONDS = 600

DEFAULT_GITLAB_HOST = "https://gitlab.com"


def _webhook_url(provider: str) -> str:
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}/api/v1/webhooks/{provider}"


def _callback_url(provider: str) -> str:
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}/api/v1/vcs/{provider}/callback"


# ---------------------------------------------------------------------------
# Installations: list / create / delete / repositories / rotate-secret
# ---------------------------------------------------------------------------


class InstallationListCreateView(APIView):
    """`GET`/`POST settings/installations`.

    `POST` is the Bitbucket/GitLab-token form -- GitHub is never created here.
    It only ever arrives through `GithubCallbackView`, the one place that can
    actually prove the App was installed rather than taking an admin's word
    for an installation id.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=InstallationListResponseSerializer)
    def get(self, request, **kwargs):
        rows = Installation.objects.filter(tenant=request.tenant).order_by("-created_at")
        return Response({"installations": InstallationSerializer(rows, many=True).data})

    @extend_schema(request=InstallationCreateSerializer, responses=InstallationCreatedSerializer)
    def post(self, request, **kwargs):
        params = InstallationCreateSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        provider = data["provider"]
        external_id = data["external_id"]
        credentials = data["credentials"]

        if provider == Installation.Provider.BITBUCKET:
            client = providers.bitbucket.client_for(credentials)
            if not providers.bitbucket.probe_workspace(client, external_id):
                return Response(
                    {"detail": "Bitbucket rejected these credentials."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            existing = installations.bind_or_conflict(request.tenant, provider, external_id)
        except AlreadyBound:
            # Never names the other tenant (invariant 3's sibling: a 409 body
            # that did would turn this endpoint into an org-existence oracle
            # for whoever else holds the installation).
            return Response(
                {"detail": "This installation is already connected to another organisation."},
                status=status.HTTP_409_CONFLICT,
            )
        if existing is not None:
            return Response(
                {"detail": "This installation is already connected."},
                status=status.HTTP_409_CONFLICT,
            )

        secret = installations.generate_webhook_secret()
        installation = installations.create_installation(
            request.tenant,
            provider=provider,
            external_id=external_id,
            credentials=credentials,
            webhook_secret=secret,
            display_name=data.get("display_name") or external_id,
            created_by=request.user,
        )
        record(
            request,
            Action.INSTALLATION_CREATED,
            installation,
            after={"provider": installation.provider, "external_id": installation.external_id},
        )
        discover_repositories.delay(installation.pk)

        return Response(
            {
                "installation": InstallationSerializer(installation).data,
                "webhook_secret": secret,
                "webhook_url": _webhook_url(provider),
            },
            status=status.HTTP_201_CREATED,
        )


class InstallationDetailView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def delete(self, request, installation_id, **kwargs):
        # Filtered by tenant, never `get(pk=)` alone: a foreign tenant's
        # installation id must 404, not delete someone else's connection.
        installation = get_object_or_404(Installation, pk=installation_id, tenant=request.tenant)
        before = {"provider": installation.provider, "external_id": installation.external_id}
        installations.remove_installation(installation)
        record(
            request,
            Action.INSTALLATION_REMOVED,
            "Installation",
            target_id=str(installation_id),
            before=before,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class InstallationRepositoriesView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "analytics"

    @extend_schema(responses=RepositoryListResponseSerializer)
    def get(self, request, installation_id, **kwargs):
        get_object_or_404(Installation, pk=installation_id, tenant=request.tenant)
        rows = Repository.objects.filter(
            tenant=request.tenant, installation_id=installation_id
        ).order_by("repo_key")
        return Response({"repositories": RepositorySerializer(rows, many=True).data})


class RotateWebhookSecretView(APIView):
    """`rotate-secret` is the answer to "our secret leaked": the old secret
    stops verifying the instant this saves (SEC-12), because every receiver in
    `vcs.webhooks` decrypts the current row on every delivery -- there is no
    window where both the old and new secret work."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=WebhookSecretSerializer)
    def post(self, request, installation_id, **kwargs):
        installation = get_object_or_404(Installation, pk=installation_id, tenant=request.tenant)
        secret = installations.rotate_webhook_secret(installation)
        record(
            request,
            Action.INSTALLATION_SECRET_ROTATED,
            installation,
        )
        return Response(WebhookSecretSerializer({"webhook_secret": secret}).data)


class ProviderDescriptorsView(APIView):
    """What an operator pastes into the provider's own App/webhook settings --
    derived from `PUBLIC_BASE_URL`, the public HTTPS origin of the edge, never
    from the request `Host` header, which a reverse proxy can rewrite."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "analytics"

    @extend_schema(responses=ProviderDescriptorListResponseSerializer)
    def get(self, request, **kwargs):
        rows = [
            {
                "provider": Installation.Provider.GITHUB,
                "webhook_url": _webhook_url(Installation.Provider.GITHUB),
                "callback_url": _callback_url(Installation.Provider.GITHUB),
                "configured": bool(settings.GITHUB_APP_ID and settings.GITHUB_APP_PRIVATE_KEY),
            },
            {
                "provider": Installation.Provider.GITLAB,
                "webhook_url": _webhook_url(Installation.Provider.GITLAB),
                "callback_url": _callback_url(Installation.Provider.GITLAB),
                "configured": bool(settings.GITLAB_OAUTH_CLIENT_ID),
            },
            {
                "provider": Installation.Provider.BITBUCKET,
                "webhook_url": _webhook_url(Installation.Provider.BITBUCKET),
                "callback_url": "",
                "configured": True,
            },
        ]
        return Response({"providers": ProviderDescriptorSerializer(rows, many=True).data})


# ---------------------------------------------------------------------------
# GitHub App install flow
# ---------------------------------------------------------------------------


class GithubInstallStartView(APIView):
    """`GET settings/installations/github/start`. The SPA opens the returned
    URL itself (`window.open`) rather than this endpoint issuing a redirect --
    an XHR redirect has nowhere useful to land."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=InstallStartResponseSerializer)
    def get(self, request, **kwargs):
        if not settings.GITHUB_APP_SLUG:
            return Response(
                {"detail": "GitHub App is not configured on this server."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        state = signing.dumps(
            {"t": request.tenant.pk, "u": request.user.pk}, salt=GITHUB_STATE_SALT
        )
        url = f"{settings.GITHUB_APP_INSTALL_URL}?{urlencode({'state': state})}"
        return Response({"url": url})


def _tenant_admin_from_state(request, state: str, salt: str) -> Tenant:
    """Decode a start-view state and verify the *calling* user is still an
    admin of the tenant it names. Any failure along this path is a 400 (a
    tampered or expired state) or a 404 (the state names a real tenant, but
    this user cannot act for it) -- never a 500, and the 404 never
    distinguishes "wrong tenant" from "no such tenant" (invariant 3).
    """
    try:
        data = signing.loads(state, salt=salt, max_age=STATE_MAX_AGE_SECONDS)
    except signing.BadSignature as exc:
        raise _BadState("invalid install state") from exc

    tenant = Tenant.objects.filter(pk=data.get("t")).first()
    if tenant is None or request.user.pk != data.get("u"):
        raise Http404
    is_admin = Membership.objects.filter(
        user=request.user, tenant=tenant, role__in=(Role.OWNER, Role.ADMIN)
    ).exists()
    if not is_admin:
        raise Http404
    return tenant


class _BadState(Exception):
    """The `state` parameter does not decode to a usable install session."""


class GithubCallbackView(APIView):
    """`GET /api/v1/vcs/github/callback`. Mounted outside the tenant slug --
    GitHub calls this, not the SPA -- so the tenant travels in `state`
    instead of the URL."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def get(self, request, **kwargs):
        state = request.query_params.get("state", "")
        try:
            tenant = _tenant_admin_from_state(request, state, GITHUB_STATE_SALT)
        except _BadState:
            return Response({"detail": "invalid or expired install state"}, status=400)

        installation_id = request.query_params.get("installation_id", "")
        if not installation_id:
            return Response({"detail": "missing installation_id"}, status=400)

        try:
            existing = installations.bind_or_conflict(
                tenant, Installation.Provider.GITHUB, installation_id
            )
        except AlreadyBound:
            return Response(
                {"detail": "This installation is already connected to another organisation."},
                status=status.HTTP_409_CONFLICT,
            )

        display_name = _github_account_login(installation_id) if existing is None else ""

        if existing is None:
            installation = installations.create_installation(
                tenant,
                provider=Installation.Provider.GITHUB,
                external_id=installation_id,
                # A GitHub App installation has nothing secret of its own to
                # store here -- see `vcs.github_app`'s module docstring.
                credentials="app",
                webhook_secret=settings.GITHUB_WEBHOOK_SECRET,
                display_name=display_name,
                created_by=request.user,
            )
            request.tenant = tenant  # record() reads request.tenant; unset outside the slug.
            record(
                request,
                Action.INSTALLATION_CREATED,
                installation,
                after={"provider": "github", "external_id": installation_id},
            )
            discover_repositories.delay(installation.pk)
        else:
            installation = existing

        return HttpResponseRedirect(
            f"{settings.PUBLIC_BASE_URL.rstrip('/')}/settings"
            f"?{urlencode({'org': tenant.slug, 'connected': 'github'})}"
        )


def _github_account_login(installation_id: str) -> str:
    """The org/user login an installation is on, for a human-readable label.

    Best-effort: an admin can always rename an installation later, and a
    metadata call that fails must not stop the installation from being
    created -- the pull requests it will start collecting matter far more
    than the label on the settings row.
    """
    try:
        response = httpx.get(
            f"{github_app.API_ROOT}/app/installations/{installation_id}",
            headers={
                "Authorization": f"Bearer {github_app.app_jwt()}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10.0,
        )
        response.raise_for_status()
        return (response.json().get("account") or {}).get("login") or ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# GitLab OAuth
# ---------------------------------------------------------------------------


class GitlabInstallStartView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=InstallStartResponseSerializer)
    def get(self, request, **kwargs):
        if not settings.GITLAB_OAUTH_CLIENT_ID:
            return Response(
                {"detail": "GitLab OAuth is not configured on this server."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        base_url = (request.query_params.get("base_url") or DEFAULT_GITLAB_HOST).rstrip("/")
        state = signing.dumps(
            {"t": request.tenant.pk, "u": request.user.pk, "b": base_url},
            salt=GITLAB_STATE_SALT,
        )
        query = urlencode(
            {
                "client_id": settings.GITLAB_OAUTH_CLIENT_ID,
                "redirect_uri": _callback_url(Installation.Provider.GITLAB),
                "response_type": "code",
                # Not `read_api`: `discover_repositories` creates a project
                # webhook through this same token (`providers.gitlab.
                # register_webhook`'s `POST /projects/{id}/hooks`), and
                # GitLab's hooks endpoint requires write access. A read-only
                # scope would let every read succeed and every discovery run
                # fail at the one write it needs to make, with no webhook
                # ever registered and no error surfaced anywhere near the
                # connect flow that caused it.
                "scope": "api",
                "state": state,
            }
        )
        return Response({"url": f"{base_url}/oauth/authorize?{query}"})


class GitlabCallbackView(APIView):
    """`GET /api/v1/vcs/gitlab/callback`. Mounted outside the tenant slug for
    the same reason `GithubCallbackView` is."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def get(self, request, **kwargs):
        state = request.query_params.get("state", "")
        try:
            data = signing.loads(state, salt=GITLAB_STATE_SALT, max_age=STATE_MAX_AGE_SECONDS)
        except signing.BadSignature:
            return Response({"detail": "invalid or expired install state"}, status=400)

        tenant = Tenant.objects.filter(pk=data.get("t")).first()
        if tenant is None or request.user.pk != data.get("u"):
            raise Http404
        is_admin = Membership.objects.filter(
            user=request.user, tenant=tenant, role__in=(Role.OWNER, Role.ADMIN)
        ).exists()
        if not is_admin:
            raise Http404

        code = request.query_params.get("code", "")
        if not code:
            return Response({"detail": "missing code"}, status=400)

        base_url = (data.get("b") or DEFAULT_GITLAB_HOST).rstrip("/")
        try:
            token_response = httpx.post(
                f"{base_url}/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": settings.GITLAB_OAUTH_CLIENT_ID,
                    "client_secret": settings.GITLAB_OAUTH_CLIENT_SECRET,
                    "redirect_uri": _callback_url(Installation.Provider.GITLAB),
                },
                timeout=15.0,
            )
            token_response.raise_for_status()
            token_body = token_response.json()

            user_response = httpx.get(
                f"{base_url}/api/v4/user",
                headers={"Authorization": f"Bearer {token_body['access_token']}"},
                timeout=15.0,
            )
            user_response.raise_for_status()
            user_body = user_response.json()
        except httpx.HTTPError:
            return Response({"detail": "Could not complete the GitLab authorisation."}, status=502)

        external_id = str(user_body.get("id") or "")
        if not external_id:
            return Response({"detail": "GitLab did not return a user id."}, status=502)

        try:
            existing = installations.bind_or_conflict(
                tenant, Installation.Provider.GITLAB, external_id
            )
        except AlreadyBound:
            return Response(
                {"detail": "This installation is already connected to another organisation."},
                status=status.HTTP_409_CONFLICT,
            )

        credentials = json.dumps(
            {
                "base_url": base_url,
                "access_token": token_body["access_token"],
                "refresh_token": token_body.get("refresh_token", ""),
                "expires_at": _expires_at(token_body.get("expires_in")),
            }
        )

        if existing is None:
            installation = installations.create_installation(
                tenant,
                provider=Installation.Provider.GITLAB,
                external_id=external_id,
                credentials=credentials,
                webhook_secret=installations.generate_webhook_secret(),
                display_name=user_body.get("username") or "",
                created_by=request.user,
            )
            request.tenant = tenant
            record(
                request,
                Action.INSTALLATION_CREATED,
                installation,
                after={"provider": "gitlab", "external_id": external_id},
            )
            discover_repositories.delay(installation.pk)

        return HttpResponseRedirect(
            f"{settings.PUBLIC_BASE_URL.rstrip('/')}/settings"
            f"?{urlencode({'org': tenant.slug, 'connected': 'gitlab'})}"
        )


def _expires_at(expires_in) -> str:
    seconds = int(expires_in) if expires_in else 7200
    return (timezone.now() + timedelta(seconds=seconds)).isoformat()
