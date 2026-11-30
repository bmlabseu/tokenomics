"""Organisation settings: members, invitations, read API keys and data policy."""

from __future__ import annotations

from datetime import timedelta

import features
from django.conf import settings
from django.http import Http404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import invites
from accounts.models import Membership, ReadApiKey, Role
from accounts.permissions import HasTenantAccess, IsTenantAdmin, IsTenantOwner
from audit.record import Action, record
from common import mail
from tenants import erasure, export, retention
from tenants.models import DataPolicy, Developer, Team
from vcs import scoping

# Roles at or above admin are gated by ownership, not mere admin access: an
# admin who could invite another admin (or an owner) could hand out their own
# level of power to anyone they choose, which is exactly the escalation
# IsTenantOwner exists elsewhere to prevent for DataPolicy. Invitations are the
# other place that same escalation is reachable, so the same rule applies here.
_OWNER_GATED_ROLES = {Role.OWNER, Role.ADMIN}


def owner_gated(role: str) -> bool:
    """Whether touching a membership at this role requires being an owner.

    Shared by `CanInviteRole` (a brand new invitation has only a target role)
    and `CanChangeRole` (an existing membership has both a target role and a
    current one, and either side crossing this line needs the same gate).
    """
    return role in _OWNER_GATED_ROLES


class CanInviteRole(BasePermission):
    """Refines IsTenantAdmin: inviting as owner or admin requires being one."""

    message = "Only an owner can invite someone as owner or admin."

    def has_permission(self, request, view) -> bool:
        role = (request.data or {}).get("role") or Role.MEMBER
        membership = getattr(request, "membership", None)
        if membership is None:
            return False
        if owner_gated(role):
            return membership.role == Role.OWNER
        return True


class CanChangeRole(BasePermission):
    """Refines IsTenantAdmin for one membership: promoting into, or touching an
    existing, owner/admin row requires being an owner -- the same rule
    `CanInviteRole` applies to a brand new invitation, extended to a row that
    already has a role of its own.

    Fetches the target membership here (not in the view) so the escalation
    check and the 404-for-a-foreign-tenant-membership check are the same
    lookup, and stashes it on the request so the view does not repeat it.

    Self-targeting is let through regardless of role: the view refuses it with
    a 400 and a reason, not a 403. Whether you may touch your *own* row is not
    a privilege question -- everyone with a row has one -- it is the "never
    strand a tenant with no one who can undo a mistake" invariant, which reads
    better as "you can't do that to yourself" than as a permission you lack.
    """

    message = "Only an owner can change or remove an owner or admin."

    def has_permission(self, request, view) -> bool:
        membership = getattr(request, "membership", None)
        if membership is None:
            return False

        try:
            target = Membership.objects.select_related("user", "team").get(
                pk=view.kwargs.get("membership_id"), tenant=request.tenant
            )
        except Membership.DoesNotExist:
            raise Http404 from None
        request.target_membership = target

        if target.user_id == membership.user_id:
            return True

        if owner_gated(target.role) and membership.role != Role.OWNER:
            return False

        if request.method == "PATCH":
            new_role = (request.data or {}).get("role")
            if new_role and owner_gated(new_role) and membership.role != Role.OWNER:
                return False

        return True


class InviteMemberSerializer(serializers.Serializer):
    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=Role.choices, default=Role.MEMBER)


class InvitationResponseSerializer(serializers.Serializer):
    """Never the token -- only what confirms the invite was created."""

    email = serializers.EmailField()
    role = serializers.CharField()
    tenant = serializers.CharField()
    expires_at = serializers.DateTimeField()


class InviteMemberView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin, CanInviteRole]
    throttle_scope = "settings_write"

    @extend_schema(request=InviteMemberSerializer, responses=InvitationResponseSerializer)
    def post(self, request, **kwargs):
        params = InviteMemberSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data

        invitation, token = invites.create_invitation(
            request.tenant, data["email"], invited_by=request.user, role=data["role"]
        )
        _send_invitation_email(invitation, token)
        record(
            request,
            Action.INVITATION_CREATED,
            invitation,
            after={"email": invitation.email, "role": invitation.role},
        )

        return Response(
            {
                "email": invitation.email,
                "role": invitation.role,
                "tenant": request.tenant.slug,
                "expires_at": invitation.expires_at,
            },
            status=status.HTTP_201_CREATED,
        )


def _send_invitation_email(invitation, token: str) -> None:
    link = f"{settings.PUBLIC_BASE_URL.rstrip('/')}/accept-invite?token={token}"
    mail.send(
        to=invitation.email,
        subject=f"You've been invited to {invitation.tenant.name} on Tokenomics",
        body=f"You've been invited to join {invitation.tenant.name} on Tokenomics "
        f"as {invitation.role}.\n\n{link}\n\n"
        "This invitation expires in 14 days.",
    )


# ---------------------------------------------------------------------------
# Teams -- read-only, so the members panel has something to assign a
# team_lead to. Team rows themselves come from telemetry ingestion matching
# the `team.id` OTel resource attribute, not from this API; there is no
# create/rename surface here, only a list of what already exists.
# ---------------------------------------------------------------------------


class TeamOptionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class TeamListView(APIView):
    permission_classes = [HasTenantAccess]
    throttle_scope = "analytics"

    @extend_schema(responses=TeamOptionSerializer(many=True))
    def get(self, request, **kwargs):
        teams = Team.objects.filter(tenant=request.tenant).order_by("name")
        return Response({"teams": TeamOptionSerializer(teams, many=True).data})


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------

# Declaration order of Role's choices, used to rank a member list -- owner
# first, billing last -- rather than alphabetically, which would scatter
# owners and admins across a long list.
_ROLE_RANK = {role: index for index, role in enumerate(Role.values)}


class MemberSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    user = serializers.SerializerMethodField()
    role = serializers.CharField()
    team = serializers.SerializerMethodField()
    source = serializers.CharField()
    created_at = serializers.DateTimeField()

    def get_user(self, membership: Membership) -> dict:
        return {
            "id": membership.user_id,
            "email": membership.user.email,
            "display_name": membership.user.display_name,
        }

    def get_team(self, membership: Membership) -> dict | None:
        if membership.team_id is None:
            return None
        return {"id": membership.team_id, "name": membership.team.name}


class MemberListView(APIView):
    """Every member of the organisation.

    Any member may read this -- it is who is in the room, not analytics data,
    and gating it to admins would leave an ordinary member unable to even see
    who to ask for help.
    """

    permission_classes = [HasTenantAccess]
    throttle_scope = "analytics"

    @extend_schema(responses=MemberSerializer(many=True))
    def get(self, request, **kwargs):
        memberships = Membership.objects.filter(tenant=request.tenant).select_related(
            "user", "team"
        )
        ordered = sorted(
            memberships,
            key=lambda member: (_ROLE_RANK.get(member.role, len(_ROLE_RANK)), member.user.email),
        )
        return Response({"members": MemberSerializer(ordered, many=True).data})


class MemberUpdateSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=Role.choices)
    team = serializers.IntegerField(required=False, allow_null=True)


def _owner_count(tenant) -> int:
    return Membership.objects.filter(tenant=tenant, role=Role.OWNER).count()


class MemberDetailView(APIView):
    """Change a member's role and team, or remove them.

    `CanChangeRole` has already fetched `request.target_membership` and ruled
    out the escalation case; what is left here is the two invariants a
    permission class cannot express as a boolean -- self-service and the last
    owner -- both of which get a 400 with a reason rather than a bare refusal.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin, CanChangeRole]
    throttle_scope = "settings_write"

    @extend_schema(request=MemberUpdateSerializer, responses=MemberSerializer)
    def patch(self, request, membership_id, **kwargs):
        target: Membership = request.target_membership

        if target.user_id == request.user.id:
            # Never a side effect of editing your own row: the invariant this
            # closes (a tenant must always have someone who can undo a
            # mistake) needs a second, deliberate actor, not a click.
            return Response(
                {"detail": "You cannot change your own role."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        params = MemberUpdateSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        new_role = data["role"]

        if (
            target.role == Role.OWNER
            and new_role != Role.OWNER
            and _owner_count(request.tenant) <= 1
        ):
            return Response(
                {"detail": "An organisation must keep at least one owner."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        team = None
        if new_role == Role.TEAM_LEAD:
            team_id = data.get("team")
            if not team_id:
                return Response(
                    {"team": "Required when role is 'team_lead'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                team = Team.objects.get(pk=team_id, tenant=request.tenant)
            except Team.DoesNotExist:
                return Response(
                    {"team": "No such team in this organisation."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        before = {"role": target.role, "team": target.team_id}
        target.role = new_role
        target.team = team
        target.save(update_fields=["role", "team"])

        record(
            request,
            Action.MEMBER_ROLE_CHANGED,
            target,
            before=before,
            after={"role": target.role, "team": target.team_id},
        )

        return Response(MemberSerializer(target).data)

    def delete(self, request, membership_id, **kwargs):
        target: Membership = request.target_membership

        if target.user_id == request.user.id:
            return Response(
                {"detail": "You cannot remove yourself."}, status=status.HTTP_400_BAD_REQUEST
            )
        if target.role == Role.OWNER and _owner_count(request.tenant) <= 1:
            return Response(
                {"detail": "An organisation must keep at least one owner."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        before = {"role": target.role, "email": target.user.email}
        removed_user = target.user
        target.delete()

        # A removed member's access must end now, not whenever their cookie
        # happens to expire -- their dashboard tab is often still open. Every
        # session, not just ones touching this tenant: sessions here are not
        # tenant-scoped (one login covers every organisation a person is a
        # member of), so there is no narrower revoke that still guarantees
        # this organisation's data stops being reachable.
        from accounts import sessions as accounts_sessions

        accounts_sessions.revoke_all(removed_user)

        record(
            request,
            Action.MEMBER_REMOVED,
            "Membership",
            target_id=str(membership_id),
            before=before,
        )

        return Response(status=status.HTTP_204_NO_CONTENT)


class PendingInvitationSerializer(serializers.Serializer):
    """Every field on a pending invitation except the token -- the one field
    that would let the reader redeem someone else's invite."""

    id = serializers.IntegerField()
    email = serializers.EmailField()
    role = serializers.CharField()
    invited_by = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField()

    def get_invited_by(self, invitation) -> str | None:
        return invitation.invited_by.email if invitation.invited_by_id else None


class InvitationListView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "analytics"

    @extend_schema(responses=PendingInvitationSerializer(many=True))
    def get(self, request, **kwargs):
        pending = (
            invites.pending_for(request.tenant).select_related("invited_by").order_by("-created_at")
        )
        return Response({"invitations": PendingInvitationSerializer(pending, many=True).data})


class InvitationDetailView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    def delete(self, request, invitation_id, **kwargs):
        try:
            # `pending_for` is the same "still redeemable" definition
            # `accept_invitation` uses -- an invitation that has already
            # expired is, correctly, indistinguishable here from one that
            # never existed in this tenant.
            invitation = invites.pending_for(request.tenant).get(pk=invitation_id)
        except invites.Invitation.DoesNotExist:
            raise Http404 from None

        invites.revoke(invitation)
        record(
            request,
            Action.INVITATION_REVOKED,
            invitation,
            after={"email": invitation.email},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Read API keys -- the BI credential, gated on the organizations:api-keys flag
# ---------------------------------------------------------------------------


class HasApiKeysFeature(BasePermission):
    """404s the whole surface when the flag is off, as if the routes did not
    exist -- consistent with every other feature gate in the product, and
    simpler for a client to reason about than a 200 with an empty body."""

    def has_permission(self, request, view) -> bool:
        if not features.has("organizations:api-keys", getattr(request, "tenant", None)):
            raise Http404
        return True


class ReadApiKeySerializer(serializers.Serializer):
    """Never `key_hash` -- the whole point of hashing it is that it does not
    leave the server, and a serializer is the one place that promise is kept
    or broken for every response this view will ever send."""

    id = serializers.IntegerField()
    label = serializers.CharField()
    prefix = serializers.CharField()
    created_by = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    last_used_at = serializers.DateTimeField(allow_null=True)
    expires_at = serializers.DateTimeField(allow_null=True)
    revoked_at = serializers.DateTimeField(allow_null=True)

    def get_created_by(self, key: ReadApiKey) -> str | None:
        return key.created_by.email if key.created_by_id else None


class IssueReadApiKeyRequestSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=100)
    expires_in_days = serializers.IntegerField(min_value=1, required=False, allow_null=True)


class IssuedReadApiKeyResponseSerializer(serializers.Serializer):
    """The raw key is shown here, once, and never appears in any other
    response -- `ReadApiKeySerializer` above has no field for it."""

    key = ReadApiKeySerializer()
    raw = serializers.CharField()


class ApiKeyListView(APIView):
    """List and issue read-only BI credentials.

    Listing is admin-and-up: seeing which integrations exist is operational
    visibility, the same level `IsTenantAdmin` already grants over ingest
    keys. Issuing is owner-only -- a read key is scoped to the whole tenant
    with no further gate, so minting one is exactly the level of power
    `IsTenantOwner` exists to keep out of an admin's hands for free.
    """

    throttle_scope = "settings_write"

    def get_permissions(self):
        base = [HasTenantAccess(), HasApiKeysFeature()]
        if self.request.method == "POST":
            return [*base, IsTenantOwner()]
        return [*base, IsTenantAdmin()]

    @extend_schema(responses=ReadApiKeySerializer(many=True))
    def get(self, request, **kwargs):
        keys = (
            ReadApiKey.objects.filter(tenant=request.tenant)
            .select_related("created_by")
            .order_by("-created_at")
        )
        return Response({"keys": ReadApiKeySerializer(keys, many=True).data})

    @extend_schema(
        request=IssueReadApiKeyRequestSerializer, responses=IssuedReadApiKeyResponseSerializer
    )
    def post(self, request, **kwargs):
        params = IssueReadApiKeyRequestSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data

        expires_at = None
        if data.get("expires_in_days"):
            expires_at = timezone.now() + timedelta(days=data["expires_in_days"])

        key, raw = ReadApiKey.issue(
            request.tenant, data["label"], created_by=request.user, expires_at=expires_at
        )
        record(
            request,
            Action.READ_API_KEY_ISSUED,
            key,
            after={"label": key.label, "prefix": key.prefix, "expires_at": key.expires_at},
        )
        return Response(
            {"key": ReadApiKeySerializer(key).data, "raw": raw}, status=status.HTTP_201_CREATED
        )


class ApiKeyDetailView(APIView):
    permission_classes = [HasTenantAccess, HasApiKeysFeature, IsTenantOwner]
    throttle_scope = "settings_write"

    def delete(self, request, key_id, **kwargs):
        try:
            key = ReadApiKey.objects.get(pk=key_id, tenant=request.tenant)
        except ReadApiKey.DoesNotExist:
            raise Http404 from None

        before = {"label": key.label, "revoked_at": key.revoked_at}
        key.revoke()
        record(
            request,
            Action.READ_API_KEY_REVOKED,
            key,
            before=before,
            after={"revoked_at": key.revoked_at},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# The two policy fields an admin may change, and only towards collecting less.
#
# Everything else on DataPolicy stays owner-only, for the reason
# `Membership.can_change_policy` gives: administering the product and widening
# what it reports about people are deliberately different powers. The
# repository filter is the one field where that rule needs a direction rather
# than a gate.
#
# Turning collection off is the urgent direction. An admin who finds the
# pipeline recording their colleagues' side projects should be able to stop it
# in the next thirty seconds, not wait for whoever holds the owner seat to come
# back from leave. Turning it back on widens what the product records about
# people, which is precisely what the owner gate is for. `repo_allow` is
# owner-only in both directions -- adding a pattern only ever includes more.
ADMIN_MAY_NARROW = frozenset({"collect_local_repos", "collect_unknown_repos"})

# Parses the request the same way the serializer will, so "false" and false are
# not two different answers depending on which side of validation you ask.
_BOOLEAN = serializers.BooleanField()


class CanChangePolicy(BasePermission):
    """Owner for anything; admin only to narrow what is collected."""

    # Two refusals, because they are two different facts about the caller and
    # a reader acts on them differently: one person needs a narrower request,
    # the other needs a different role. A single message would send an admin
    # looking for the owner when their own request was simply too broad.
    NOT_PERMITTED = "Only an owner or admin can change the data policy."
    WIDENING = "Only an organisation owner can widen what this organisation collects."

    message = NOT_PERMITTED

    def has_permission(self, request, view) -> bool:
        membership = getattr(request, "membership", None)
        if membership is None:
            return False
        if membership.can_change_policy:
            return True
        if membership.role != Role.ADMIN:
            self.message = self.NOT_PERMITTED
            return False

        self.message = self.WIDENING

        data = request.data if isinstance(request.data, dict) else {}
        if not data:
            return False
        for field, value in data.items():
            if field not in ADMIN_MAY_NARROW:
                return False
            try:
                if _BOOLEAN.to_internal_value(value) is not False:
                    return False
            except serializers.ValidationError:
                return False
        return True


class DataPolicySerializer(serializers.Serializer):
    """Every field on DataPolicy, both directions.

    One serializer for both GET and PATCH -- PATCH marks everything optional so
    a partial update only touches the fields it names, and the model itself is
    still the only place that carries defaults, so a field left out of a
    request is left exactly as it was.
    """

    reporting_granularity = serializers.ChoiceField(
        choices=DataPolicy.Granularity.choices, required=False
    )
    min_group_size = serializers.IntegerField(min_value=1, required=False)
    # Bounded above by the tables' own TTLs. A tenant that asks to keep raw
    # events for a year cannot be given one -- ClickHouse removes them at the
    # table's ceiling whatever this row says -- so the request is refused here
    # rather than stored and quietly overridden. `max_value` rather than a
    # silent clamp: someone who typed 365 should be told they get 90, not
    # discover it a year later.
    raw_event_retention_days = serializers.IntegerField(
        min_value=1, max_value=retention.MAX_DAYS["raw_event_retention_days"], required=False
    )
    rollup_retention_days = serializers.IntegerField(
        min_value=1, max_value=retention.MAX_DAYS["rollup_retention_days"], required=False
    )
    fact_retention_days = serializers.IntegerField(
        min_value=1, max_value=retention.MAX_DAYS["fact_retention_days"], required=False
    )
    collect_file_paths = serializers.BooleanField(required=False)
    hash_file_paths = serializers.BooleanField(required=False)
    collect_tool_details = serializers.BooleanField(required=False)
    collect_prompts = serializers.BooleanField(required=False)
    collect_line_attribution = serializers.BooleanField(required=False)
    collect_local_repos = serializers.BooleanField(required=False)
    collect_unknown_repos = serializers.BooleanField(required=False)
    repo_allow = serializers.ListField(
        child=serializers.CharField(max_length=255), required=False, max_length=200
    )
    lawful_basis_note = serializers.CharField(required=False, allow_blank=True)
    works_council_approved_at = serializers.DateTimeField(required=False, allow_null=True)

    # Read-only, and worth the two extra fields: `collect_unknown_repos=False`
    # does nothing at all until we know at least one repository the
    # organisation owns, and an admin who switches it on and sees no change
    # deserves to be told which of the two it is rather than left guessing.
    repo_filter_enforcing = serializers.SerializerMethodField()
    repo_owners = serializers.SerializerMethodField()

    def get_repo_filter_enforcing(self, policy) -> bool:
        return scoping.scope_for(policy.tenant_id).enforcing

    def get_repo_owners(self, policy) -> list[str]:
        return sorted(scoping.scope_for(policy.tenant_id).owners)


class PolicyView(APIView):
    """The organisation's own data policy.

    Readable by any member -- this is configuration about the organisation,
    not personal data about one, and someone whose own numbers are suppressed
    deserves to see why without asking an admin. Writable only by the owner:
    widening what the product reports about people is a different power from
    running it, the same distinction `Membership.can_change_policy` draws
    everywhere else this matters.
    """

    throttle_scope = "analytics"

    def get_permissions(self):
        if self.request.method == "PATCH":
            return [HasTenantAccess(), CanChangePolicy()]
        return [HasTenantAccess()]

    @extend_schema(responses=DataPolicySerializer)
    def get(self, request, **kwargs):
        return Response(DataPolicySerializer(request.tenant.policy).data)

    @extend_schema(request=DataPolicySerializer, responses=DataPolicySerializer)
    def patch(self, request, **kwargs):
        params = DataPolicySerializer(data=request.data, partial=True)
        params.is_valid(raise_exception=True)

        policy = request.tenant.policy
        before = {field: getattr(policy, field) for field in params.validated_data}
        for field, value in params.validated_data.items():
            setattr(policy, field, value)
        policy.save(update_fields=list(params.validated_data))

        # The ingest path caches this per tenant for a minute so it can be
        # consulted per record. An owner who turns collection off is entitled
        # to see it stop now, not within the minute.
        scoping.invalidate(request.tenant.pk)

        record(
            request,
            Action.POLICY_CHANGED,
            policy,
            before=before,
            after=params.validated_data,
        )

        return Response(DataPolicySerializer(policy).data)


# ---------------------------------------------------------------------------
# Reporting objection -- the GDPR objection/erasure right, one boolean.
#
# `Developer.excluded_from_reporting` already governs what the analytics layer
# shows (`analytics.queries.withheld_developer_ids`, docstring: "retained in
# aggregate, never surfaced individually"). Until now the only way to flip it
# was Django admin. These two endpoints are the same write, reachable two ways:
# an admin acting on someone else's row, and a person acting on their own --
# because withdrawing an objection is that person's right just as much as
# making one, `MyReportingView` allows both directions with no admin gate.
# ---------------------------------------------------------------------------


class ReportingSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    display_name = serializers.CharField(read_only=True)
    excluded_from_reporting = serializers.BooleanField()


class DeveloperReportingView(APIView):
    """Set or clear one developer's reporting objection.

    Admin-gated: placing (or un-placing) a *named person other than yourself*
    outside individual reporting is administering the product, the same
    reasoning `identity.views` gives for confirm/unlink -- it is not widening
    what the product collects, which is what the owner-only policy gate is
    for.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(request=ReportingSerializer, responses=ReportingSerializer)
    def patch(self, request, developer_id, **kwargs):
        developer = Developer.objects.filter(tenant=request.tenant, pk=developer_id).first()
        if developer is None:
            raise Http404

        params = ReportingSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        value = params.validated_data["excluded_from_reporting"]

        before = {"excluded_from_reporting": developer.excluded_from_reporting}
        developer.excluded_from_reporting = value
        developer.save(update_fields=["excluded_from_reporting"])

        record(
            request,
            Action.REPORTING_OBJECTION_SET,
            developer,
            before=before,
            after={"excluded_from_reporting": value},
        )

        return Response(ReportingSerializer(developer).data)


class MyReportingView(APIView):
    """Set or clear the caller's own reporting objection.

    Resolved the same way `analytics.views.TenantScopedView.window` resolves
    the GDPR self-access carve-out: the login account's own `developer_id`,
    never a caller-supplied id -- there is no id in this request at all, which
    is what keeps this endpoint from ever touching anyone else's row.
    """

    permission_classes = [HasTenantAccess]
    throttle_scope = "settings_write"

    @extend_schema(request=ReportingSerializer, responses=ReportingSerializer)
    def patch(self, request, **kwargs):
        developer_id = request.user.developer_id
        if developer_id is None:
            # Nothing to act on: the login -> Developer edge has never been
            # resolved for this person, so there is no individual row for the
            # objection to apply to.
            raise Http404
        developer = Developer.objects.filter(tenant=request.tenant, pk=developer_id).first()
        if developer is None:
            raise Http404

        params = ReportingSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        value = params.validated_data["excluded_from_reporting"]

        before = {"excluded_from_reporting": developer.excluded_from_reporting}
        developer.excluded_from_reporting = value
        developer.save(update_fields=["excluded_from_reporting"])

        record(
            request,
            Action.REPORTING_OBJECTION_SET,
            developer,
            before=before,
            after={"excluded_from_reporting": value},
        )

        return Response(ReportingSerializer(developer).data)


class EraseResultSerializer(serializers.Serializer):
    tombstone = serializers.CharField()
    clickhouse_tables_reassigned = serializers.ListField(child=serializers.CharField())
    clickhouse_tables_deleted = serializers.ListField(child=serializers.CharField())
    postgres_sessions_deleted = serializers.IntegerField()


class DeveloperEraseView(APIView):
    """Irreversible: anonymises the developer in Postgres and sweeps every
    ClickHouse table carrying their id. Owner-gated -- this is the most
    destructive endpoint in the product, one level more serious than removing
    a member, which only an owner or admin may already do."""

    permission_classes = [HasTenantAccess, IsTenantOwner]
    throttle_scope = "settings_write"

    @extend_schema(request=None, responses=EraseResultSerializer)
    def post(self, request, developer_id, **kwargs):
        try:
            developer = Developer.objects.select_related("team").get(
                pk=developer_id, tenant=request.tenant
            )
        except Developer.DoesNotExist:
            raise Http404 from None

        before = {"display_name": developer.display_name}
        result = erasure.erase_developer(request.tenant, developer)

        record(
            request,
            Action.DEVELOPER_ERASED,
            developer,
            target_id=str(developer_id),
            before=before,
            after={
                "tombstone": result.tombstone,
                "clickhouse_tables_reassigned": len(result.clickhouse_tables_reassigned),
                "clickhouse_tables_deleted": len(result.clickhouse_tables_deleted),
            },
        )

        return Response(
            {
                "tombstone": result.tombstone,
                "clickhouse_tables_reassigned": result.clickhouse_tables_reassigned,
                "clickhouse_tables_deleted": result.clickhouse_tables_deleted,
                "postgres_sessions_deleted": result.postgres_sessions_deleted,
            }
        )


class DeveloperExportView(APIView):
    """A named developer's data, for an owner responding to a subject
    access request on someone else's behalf (a support ticket, a works
    council request) -- see `MyExportView` for the self-service version."""

    permission_classes = [HasTenantAccess, IsTenantOwner]
    throttle_scope = "settings_write"

    def get(self, request, developer_id, **kwargs):
        try:
            developer = Developer.objects.select_related("team").get(
                pk=developer_id, tenant=request.tenant
            )
        except Developer.DoesNotExist:
            raise Http404 from None
        return export.stream_export(request.tenant, developer)


class MyExportView(APIView):
    """Self-service export -- resolved the same way `MyReportingView` and
    `analytics.views.TenantScopedView.window` both resolve "my own data":
    the login account's own `developer_id`, never a caller-supplied one."""

    permission_classes = [HasTenantAccess]
    throttle_scope = "settings_write"

    def get(self, request, **kwargs):
        developer_id = request.user.developer_id
        if developer_id is None:
            raise Http404
        try:
            developer = Developer.objects.select_related("team").get(
                pk=developer_id, tenant=request.tenant
            )
        except Developer.DoesNotExist:
            raise Http404 from None
        return export.stream_export(request.tenant, developer)
