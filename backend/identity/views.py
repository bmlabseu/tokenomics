"""The identity console: the surface that makes the resolution ladder operable.

`identity.resolution` has run a full ladder since it was written -- VCS commit
pairs, SAML subjects, exact email, noreply decoding, local-part on verified
domains -- and every rung it cannot settle records an `UnresolvedIdentity` with
the evidence it saw and, where a weak rung had an opinion, a proposal it
deliberately did not apply. "A weak rung proposes, a human confirms" was the
design. There has never been anywhere for the human to do it.

That is the whole of what these endpoints are. They add no resolution logic:
every write goes through `identity.api`, which is the same door the automatic
ladder uses, so a link an admin makes and a link the ladder makes are the same
kind of row and unlink the same way.

Admin-gated rather than owner-gated. Placing a person is administering the
product, not widening what it reports about them -- `permissions.IsTenantAdmin`
already names identity in its docstring for exactly that reason. It is
deliberately not member-readable: an unresolved queue is a list of email
addresses and VCS logins with the organisation's guesses attached, which is a
sharper object than anything on the analytics side.
"""

from __future__ import annotations

from django.db import transaction
from django.http import Http404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import HasTenantAccess, IsTenantAdmin
from audit.record import Action, record
from identity import api
from identity.models import Account, UnresolvedIdentity, User, UserAccount, VerifiedDomain

# An unresolved queue is unbounded in principle -- one row per identifier the
# ladder could not place -- and a page that returns all of it is a page nobody
# can act on. Oldest first: the ones that have been costing an org their
# attribution the longest.
PAGE = 200


class PersonSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    primary_email = serializers.CharField()


class UnresolvedSerializer(serializers.Serializer):
    """One account the ladder declined to place, and why."""

    account_id = serializers.IntegerField(source="account.pk")
    kind = serializers.CharField(source="account.kind")
    value = serializers.CharField(source="account.value")
    source = serializers.CharField(source="account.source")
    full_name = serializers.CharField(source="account.full_name")
    first_seen_at = serializers.DateTimeField()
    last_seen_at = serializers.DateTimeField()
    attempts = serializers.IntegerField()

    # What the ladder saw. Returned rather than summarised because the whole
    # point of this queue is that the machine could not decide -- handing the
    # person a verdict without the evidence asks them to rubber-stamp it.
    evidence = serializers.JSONField()

    proposal = serializers.SerializerMethodField()

    @extend_schema(responses=PersonSerializer)
    def get_proposal(self, row) -> dict | None:
        if row.proposed_user_id is None:
            return None
        return {
            "user": PersonSerializer(row.proposed_user).data,
            "method": row.proposed_method,
            # The rung's own confidence, unrounded. An admin deciding whether
            # to trust a guess needs the number the ladder actually held, not a
            # word we chose for it.
            "confidence": row.proposed_confidence,
        }


class UnresolvedListView(APIView):
    """Accounts whose spend is counting under `__unassigned__` right now."""

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "analytics"

    @extend_schema(responses=UnresolvedSerializer(many=True))
    def get(self, request, **kwargs):
        rows = (
            UnresolvedIdentity.objects.filter(account__tenant=request.tenant)
            .select_related("account", "proposed_user")
            .order_by("first_seen_at")[:PAGE]
        )
        return Response(
            {
                "results": UnresolvedSerializer(rows, many=True).data,
                "page_size": PAGE,
                # The queue's true length, so a full page does not read as the
                # whole of the problem.
                "total": UnresolvedIdentity.objects.filter(account__tenant=request.tenant).count(),
            }
        )


class ConfirmRequestSerializer(serializers.Serializer):
    # Omitted accepts whatever the ladder proposed. Supplied overrides it, which
    # is the case that matters: the proposal is a guess and the admin is the
    # only party who can know it is wrong.
    user_id = serializers.IntegerField(required=False)


class ConfirmView(APIView):
    """Place an unresolved account on a person, and mean it.

    `identity.confirm` is the only rung that merges, and it writes the link as
    MANUAL with `confirmed=True` -- so no later automatic rung can override it,
    and `writeback` projects it to the table the OTLP writer reads. Spend that
    was landing in `__unassigned__` starts landing on the person from the next
    enrichment onwards. It does not move spend already written; a restatement
    is a separate, deliberate operation.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(request=ConfirmRequestSerializer, responses=UnresolvedSerializer)
    @transaction.atomic
    def post(self, request, account_id: int, **kwargs):
        params = ConfirmRequestSerializer(data=request.data or {})
        params.is_valid(raise_exception=True)

        unresolved = _unresolved_or_404(request.tenant, account_id)
        # `api.confirm` deletes `unresolved` on success, and its primary key
        # *is* the account's -- Django clears `account_id` on the instance
        # once the row is gone, so the cached relation must be read now.
        account = unresolved.account

        user = None
        if "user_id" in params.validated_data:
            # Scoped to the tenant, not fetched by id: an unscoped lookup here
            # would let an admin attach their own tenant's account to a person
            # in someone else's.
            user = User.objects.filter(
                tenant=request.tenant, pk=params.validated_data["user_id"]
            ).first()
            if user is None:
                raise Http404

        try:
            link = api.confirm(unresolved, user)
        except ValueError:
            # No proposal and no choice. A 400 rather than a 500: the caller
            # can fix it by naming somebody.
            return Response(
                {"detail": "This account has no proposal, so a user_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except api.LinkConflict as conflict:
            # The account already belongs to someone with an equal or stronger
            # claim. 409, with both ids: the admin can unlink and retry, or
            # accept the existing placement.
            return Response(
                {
                    "detail": "This account is already linked to another person.",
                    "kept_user_id": conflict.kept_user_id,
                    "rejected_user_id": conflict.rejected_user_id,
                },
                status=status.HTTP_409_CONFLICT,
            )

        record(
            request,
            Action.IDENTITY_CONFIRMED,
            account,
            after={"user_id": link.user_id, "method": link.method},
        )

        return Response(
            {
                "account_id": account_id,
                "user": PersonSerializer(link.user).data,
                "method": link.method,
                "confirmed": link.confirmed,
            },
            status=status.HTTP_200_OK,
        )


class UnlinkView(APIView):
    """Split an account back out from the person it was attached to.

    Always possible, by design -- `identity.unlink` says so, and it is what
    makes confirming safe to do. A resolution nobody can undo is one an admin
    is right to hesitate over, and hesitation is how an unresolved queue grows.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=None)
    def delete(self, request, account_id: int, **kwargs):
        account = Account.objects.filter(tenant=request.tenant, pk=account_id).first()
        if account is None:
            raise Http404
        existing = UserAccount.objects.filter(account=account).first()
        if existing is None:
            raise Http404

        api.unlink(account)
        record(request, Action.IDENTITY_UNLINKED, account, before={"user_id": existing.user_id})
        return Response(status=status.HTTP_204_NO_CONTENT)


class DomainSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    domain = serializers.CharField(max_length=253)
    verified_at = serializers.DateTimeField(read_only=True, allow_null=True)
    is_verified = serializers.BooleanField(read_only=True)


class DomainListView(APIView):
    """Domains the local-part rung is allowed to reason about.

    `victor@` matching `victor@` across two unrelated domains is a guess, not
    evidence, so `resolution.by_local_part` runs only on domains a tenant has
    proved it controls. Adding one here therefore widens what the ladder will
    infer, which is why it is an administrative act with a record rather than a
    setting.

    Adding does not verify. `verified_at` stays null until domain control is
    actually proved, and `resolution.verified_domains` reads only verified
    rows -- so an added-but-unverified domain changes nothing yet, and says so.
    """

    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=DomainSerializer(many=True))
    def get(self, request, **kwargs):
        rows = VerifiedDomain.objects.filter(tenant=request.tenant).order_by("domain")
        return Response({"results": DomainSerializer(rows, many=True).data})

    @extend_schema(request=DomainSerializer, responses=DomainSerializer)
    def post(self, request, **kwargs):
        params = DomainSerializer(data=request.data)
        params.is_valid(raise_exception=True)

        domain = params.validated_data["domain"].strip().lower().lstrip("@")
        if not domain:
            return Response(
                {"domain": ["A domain is required."]}, status=status.HTTP_400_BAD_REQUEST
            )

        row, created = VerifiedDomain.objects.get_or_create(tenant=request.tenant, domain=domain)
        if created:
            record(request, Action.DOMAIN_ADDED, row, after={"domain": row.domain})
        return Response(
            DomainSerializer(row).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class DomainDetailView(APIView):
    permission_classes = [HasTenantAccess, IsTenantAdmin]
    throttle_scope = "settings_write"

    @extend_schema(responses=None)
    def delete(self, request, domain_id: int, **kwargs):
        row = VerifiedDomain.objects.filter(tenant=request.tenant, pk=domain_id).first()
        if row is None:
            raise Http404
        domain = row.domain
        row.delete()
        record(
            request,
            Action.DOMAIN_REMOVED,
            "VerifiedDomain",
            target_id=str(domain_id),
            before={"domain": domain},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


def _unresolved_or_404(tenant, account_id: int) -> UnresolvedIdentity:
    row = (
        UnresolvedIdentity.objects.filter(account__tenant=tenant, account_id=account_id)
        .select_related("account", "proposed_user")
        .first()
    )
    if row is None:
        # 404 and never 403, for a foreign tenant's account id as much as for a
        # nonexistent one -- the distinction is what turns an id space into an
        # oracle.
        raise Http404
    return row
