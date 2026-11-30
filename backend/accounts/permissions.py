"""Tenant access control. Runs after authentication, so it covers both session
users and read-API-key callers."""

from __future__ import annotations

from django.http import Http404
from rest_framework.permissions import BasePermission

from accounts.models import Membership, Role


class HasTenantAccess(BasePermission):
    """Resolve `{tenant_slug}` against the caller and attach the membership.

    Raises 404, never 403, when the caller has no membership. A 403 confirms the
    tenant exists, which turns the URL space into an organisation-name oracle;
    404 makes an unauthorised slug indistinguishable from a nonexistent one.
    """

    def has_permission(self, request, view) -> bool:
        slug = getattr(request, "tenant_slug", None)
        if not slug:
            return False

        # A read API key authenticates as a tenant, not a person. It may only
        # ever address the tenant it was issued for.
        api_key_tenant_id = getattr(request, "api_key_tenant_id", None)
        if api_key_tenant_id is not None:
            from tenants.models import Tenant

            try:
                tenant = Tenant.objects.get(slug=slug, pk=api_key_tenant_id)
            except Tenant.DoesNotExist:
                raise Http404 from None
            request.tenant = tenant
            request.membership = None
            return True

        if not request.user or not request.user.is_authenticated:
            return False

        try:
            membership = Membership.objects.select_related("tenant", "tenant__policy", "team").get(
                user=request.user, tenant__slug=slug
            )
        except Membership.DoesNotExist:
            raise Http404 from None

        request.tenant = membership.tenant
        request.membership = membership
        return True


class IsTenantOwner(BasePermission):
    """Owner-only surfaces: data policy, billing, tenant deletion."""

    message = "Only an organisation owner can change this."

    def has_permission(self, request, view) -> bool:
        membership = getattr(request, "membership", None)
        return membership is not None and membership.role == Role.OWNER


class IsTenantAdmin(BasePermission):
    """Owner or admin: members, teams, ingest keys, VCS connection, identity."""

    def has_permission(self, request, view) -> bool:
        membership = getattr(request, "membership", None)
        return membership is not None and membership.role in (Role.OWNER, Role.ADMIN)


class CanReadAnalytics(BasePermission):
    """Any membership can read analytics.

    What they actually *see* is decided in the query layer by role and by
    DataPolicy, not here -- a permission class that returns True/False cannot
    express "this role sees team rollups but not individuals".
    """

    def has_permission(self, request, view) -> bool:
        return (
            getattr(request, "membership", None) is not None
            or getattr(request, "api_key_tenant_id", None) is not None
        )
