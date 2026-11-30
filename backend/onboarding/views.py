"""Self-onboarding API.

A developer who was invited or provisioned by SSO lands here as a plain member
and needs one thing: exactly what to run on their machine.
"""

from __future__ import annotations

import features
from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import invites
from accounts.models import Membership, Role
from accounts.permissions import HasTenantAccess, IsTenantAdmin
from analytics.queries import Scope
from audit.record import Action, record
from onboarding import agents, keys, verify
from onboarding.agents.base import SetupContext

# Response shapes for the schema. These views return dicts assembled from
# several sources, so there is nothing to serialise through -- these exist so
# the generated client has types instead of an empty object.


class _Snippet(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    language = serializers.CharField()
    content = serializers.CharField()


class _AgentDescriptor(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    supported = serializers.BooleanField()
    reason = serializers.CharField(required=False, allow_blank=True)
    steps = serializers.ListField(child=serializers.CharField(), required=False)
    snippets = _Snippet(many=True, required=False)
    notes = serializers.ListField(child=serializers.CharField(), required=False)


class SetupResponseSerializer(serializers.Serializer):
    agents = _AgentDescriptor(many=True)


class _Check(serializers.Serializer):
    ok = serializers.BooleanField()
    last_seen = serializers.DateTimeField(allow_null=True, required=False)
    hint = serializers.CharField(required=False, allow_blank=True)


class VerifyResponseSerializer(serializers.Serializer):
    """Hints, not booleans: every failure here is silent by design."""

    waiting = serializers.BooleanField()
    checks = serializers.DictField(child=_Check())


class _TenantRef(serializers.Serializer):
    slug = serializers.CharField()
    name = serializers.CharField()


class _TeamRef(serializers.Serializer):
    external_id = serializers.CharField()
    name = serializers.CharField()


class _Membership(serializers.Serializer):
    tenant = _TenantRef()
    role = serializers.CharField()
    team = _TeamRef(allow_null=True)
    source = serializers.CharField()


class _User(serializers.Serializer):
    id = serializers.IntegerField()
    email = serializers.EmailField()
    display_name = serializers.CharField(allow_blank=True)


class _Policy(serializers.Serializer):
    """The fields a client needs to render its own posture, not the whole row.

    Retention days and the lawful-basis note are for a settings screen an admin
    reaches through IsTenantOwner, not for every member's bootstrap payload.
    """

    reporting_granularity = serializers.CharField()
    min_group_size = serializers.IntegerField()
    collect_line_attribution = serializers.BooleanField()


class MeResponseSerializer(serializers.Serializer):
    """Kept in sync with MeView.get() by hand -- there is no other check.

    This drifted from the real response before: flat email/display_name here,
    nested under `user` in practice; active_tenant declared as a bare string,
    returned as a dict; role missing from the schema entirely. Anything
    generated from it was wrong on four of five fields.
    `test_the_response_declares_every_field_the_schema_promises` in
    test_onboarding.py asserts the two agree, so the next drift fails a test
    instead of shipping.
    """

    user = _User()
    memberships = _Membership(many=True)
    active_tenant = _TenantRef(allow_null=True)
    role = serializers.CharField(allow_null=True)
    policy = _Policy(allow_null=True)
    # A flat map, not a role name, because policy narrows what a role would
    # otherwise be allowed to do -- see analytics.queries.Scope. The SPA tests
    # a capability, never a role string, so a policy change changes what
    # renders without a frontend deploy.
    capabilities = serializers.DictField(child=serializers.BooleanField())
    features = serializers.DictField(child=serializers.BooleanField())
    plugin_features = serializers.ListField(child=serializers.CharField())


class IssueKeyRequestSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=100)


class VerifyRequestSerializer(serializers.Serializer):
    session_id = serializers.CharField(required=False, allow_blank=True)


class SwitchTenantRequestSerializer(serializers.Serializer):
    active_tenant = serializers.SlugField()


class AcceptInvitationRequestSerializer(serializers.Serializer):
    token = serializers.CharField()


class IngestKeySerializer(serializers.Serializer):
    """The plaintext key is returned once, at issue, and never again."""

    key = serializers.CharField()
    prefix = serializers.CharField()


class AcceptInvitationResponseSerializer(serializers.Serializer):
    tenant = serializers.CharField()
    role = serializers.CharField()


class OnboardingView(APIView):
    permission_classes = [HasTenantAccess]
    throttle_scope = "analytics"


class SetupView(OnboardingView):
    """Everything the landing page renders, one entry per CLI agent."""

    @extend_schema(responses=SetupResponseSerializer)
    def get(self, request, **kwargs):
        tenant = request.tenant
        ingest_key, available = keys.current_key(tenant, request.user)
        context = _context(request, ingest_key, available)

        return Response(
            {
                "tenant": {"slug": tenant.slug, "name": tenant.name},
                "endpoint": context.endpoint,
                "ingest_key": {
                    "value": ingest_key,
                    "available": available,
                    "label": keys.label_for(request.user),
                },
                "agents": [descriptor.as_dict() for descriptor in agents.describe_all(context)],
            }
        )


class KeyView(OnboardingView):
    """Mint a replacement ingest key for the caller.

    Explicitly a POST: the previous key is revoked, so any machine still using
    it stops reporting.

    Admin-gated for that reason. Every member could do this, which made
    silently halting telemetry across the whole fleet a single request away for
    anyone who had been invited to look at a dashboard.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(request=IssueKeyRequestSerializer, responses=IngestKeySerializer)
    def post(self, request, **kwargs):
        raw = keys.issue(request.tenant, request.user)
        record(
            request,
            Action.INGEST_KEY_ROTATED,
            "IngestKey",
            after={
                "label": keys.label_for(request.user),
                # The same slice IngestKey.issue stores as `prefix` -- not
                # secret (it is displayed in the UI), and lets an operator
                # match this row to the key table without ever touching `raw`.
                "prefix": raw[:12],
            },
        )
        return Response(
            {"value": raw, "available": True, "label": keys.label_for(request.user)},
            status=status.HTTP_201_CREATED,
        )


class VerifyView(OnboardingView):
    """Per-check diagnosis for the "waiting for your first event" screen."""

    @extend_schema(request=VerifyRequestSerializer, responses=VerifyResponseSerializer)
    def post(self, request, **kwargs):
        return Response(verify.run(request.tenant, request.user))


class MeView(APIView):
    """The SPA's bootstrap payload: who, where, and what is switched on."""

    throttle_scope = "analytics"

    @extend_schema(responses=MeResponseSerializer)
    def get(self, request):
        user = _person(request)
        memberships = list(
            Membership.objects.filter(user=user).select_related("tenant", "tenant__policy", "team")
        )
        active = _active_membership(request, memberships)

        return Response(
            {
                "user": {
                    "id": user.pk,
                    "email": user.email,
                    "display_name": user.display_name,
                },
                "memberships": [_membership(item) for item in memberships],
                "active_tenant": _tenant(active.tenant) if active else None,
                "role": active.role if active else None,
                "policy": _policy(active.tenant.policy) if active else None,
                "capabilities": _capabilities(active) if active else {},
                "features": features.all_for(active.tenant if active else None),
                # Which of those `False` flags are "not entitled" (an
                # upgrade this deployment could sell) vs. "no plugin
                # installed provides this at all" -- see
                # features.plugin_declared's own docstring. FeatureGate.vue
                # reads this to decide whether to link an upgrade at all.
                "plugin_features": features.plugin_declared(),
            }
        )

    @extend_schema(request=SwitchTenantRequestSerializer, responses=MeResponseSerializer)
    def post(self, request):
        """Switch the active tenant. The slug is validated against memberships,
        so it selects a view rather than granting one."""
        user = _person(request)
        slug = request.data.get("active_tenant")
        if not Membership.objects.filter(user=user, tenant__slug=slug).exists():
            raise PermissionDenied("Not a member of that organisation")
        request.session["active_tenant"] = slug
        return self.get(request)


class AcceptInvitationView(APIView):
    """Redeem an invitation token for the signed-in user."""

    throttle_scope = "auth"

    class Input(serializers.Serializer):
        token = serializers.CharField(max_length=500)

    @extend_schema(
        request=AcceptInvitationRequestSerializer, responses=AcceptInvitationResponseSerializer
    )
    def post(self, request):
        user = _person(request)
        payload = self.Input(data=request.data)
        payload.is_valid(raise_exception=True)

        try:
            membership = invites.accept_invitation(payload.validated_data["token"], user)
        except invites.InvitationInvalid as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {"tenant": _tenant(membership.tenant), "role": membership.role},
            status=status.HTTP_201_CREATED,
        )


def _context(request, ingest_key: str, available: bool) -> SetupContext:
    from vcs import scoping

    tenant = request.tenant
    team = getattr(request.membership, "team", None)
    policy = scoping.client_policy(tenant.pk)
    return SetupContext(
        tenant_slug=tenant.slug,
        tenant_name=tenant.name,
        endpoint=settings.PUBLIC_BASE_URL.rstrip("/"),
        ingest_key=ingest_key,
        ingest_key_available=available,
        team_external_id=team.external_id if team else "",
        cost_center=team.cost_center if team else "",
        # Owners become globs; a repository inventory never leaves the server.
        repo_allow=tuple(
            [f"{owner}/*" for owner in policy["repo_owners"]] + list(policy["repo_allow"])
        ),
        collect_local_repos=policy["collect_local_repos"],
        collect_unknown_repos=policy["collect_unknown_repos"],
    )


def _person(request):
    # A read API key authenticates as a tenant, not a person, and has no
    # memberships or email to report.
    user = request.user
    if getattr(user, "pk", None) is None:
        raise PermissionDenied("This endpoint is for signed-in users")
    return user


def _active_membership(request, memberships: list[Membership]) -> Membership | None:
    slug = request.session.get("active_tenant")
    for membership in memberships:
        if membership.tenant.slug == slug:
            return membership
    return memberships[0] if memberships else None


def _membership(membership: Membership) -> dict:
    return {
        "tenant": _tenant(membership.tenant),
        "role": membership.role,
        "team": (
            {"external_id": membership.team.external_id, "name": membership.team.name}
            if membership.team
            else None
        ),
        "source": membership.source,
    }


def _tenant(tenant) -> dict:
    return {"slug": tenant.slug, "name": tenant.name}


def _policy(policy) -> dict:
    return {
        "reporting_granularity": policy.reporting_granularity,
        "min_group_size": policy.min_group_size,
        "collect_line_attribution": policy.collect_line_attribution,
    }


def _capabilities(membership: Membership) -> dict:
    """What this membership may do, as flat booleans the SPA tests directly.

    `developers.read.all` reuses `Scope.individuals_allowed` rather than
    re-deriving it -- that property is the one place policy and role are
    already combined correctly, and repeating its logic here is exactly how
    two answers for the same question end up disagreeing.
    """
    admin = membership.role in (Role.OWNER, Role.ADMIN)
    scope = Scope(policy=membership.tenant.policy, role=membership.role)
    return {
        "policy.write": membership.can_change_policy,
        "billing.read": True,
        "members.write": admin,
        "teams.write": admin,
        "vcs.write": admin,
        "keys.write": admin,
        "identity.write": admin,
        "developers.read.all": scope.individuals_allowed,
    }
