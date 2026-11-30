"""Identifier-first login.

The page asks for an email and nothing else; `/auth/realm` decides what happens
next. That is what lets one login page serve a solo trial user and a 2000-seat
enterprise whose IdP is mandatory.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import authenticate, login, logout, password_validation
from django.core.exceptions import ValidationError as DjangoValidationError
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import auth_registry, lockout, mfa, verification
from accounts import sessions as accounts_sessions
from accounts.models import User, UserSession
from accounts.security_audit import record_for_user
from audit.record import Action
from common import mail
from tenants import provisioning
from tenants.models import Tenant

logger = logging.getLogger(__name__)


class RealmSerializer(serializers.Serializer):
    email = serializers.EmailField()


class RealmResponseSerializer(serializers.Serializer):
    """What the identifier-first login page routes on."""

    method = serializers.ChoiceField(choices=["password", "sso"])
    tenant = serializers.CharField(allow_null=True)
    provider = serializers.CharField(required=False)
    start_url = serializers.CharField(required=False)
    password_allowed = serializers.BooleanField(required=False)
    social = serializers.ListField(child=serializers.CharField(), required=False)


class SessionSerializer(serializers.Serializer):
    email = serializers.EmailField()
    display_name = serializers.CharField(allow_blank=True)


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(trim_whitespace=False)


@extend_schema(request=RealmSerializer, responses=RealmResponseSerializer)
@method_decorator(ensure_csrf_cookie, name="dispatch")
class RealmView(APIView):
    """How should this address authenticate?

    Deliberately says nothing about whether the account exists -- only how the
    *domain* is configured. Answering "no such user" here would turn the login
    page into a membership oracle for any organisation using the product.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        params = RealmSerializer(data=request.data)
        params.is_valid(raise_exception=True)

        realm = auth_registry.resolve_realm(params.validated_data["email"])
        # Seeds the CSRF cookie the SPA echoes back on the login POST.
        get_token(request)
        return Response(realm)


@extend_schema(request=LoginSerializer, responses=SessionSerializer)
class LoginView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        params = LoginSerializer(data=request.data)
        params.is_valid(raise_exception=True)

        email = params.validated_data["email"]
        realm = auth_registry.resolve_realm(email)

        # A tenant that requires SSO must not be reachable by password, even for
        # a user who still has one set. This is the control an enterprise
        # security review asks for by name.
        if realm.get("method") == "sso" and not realm.get("password_allowed", True):
            return Response(
                {"detail": "This organisation requires single sign-on.", "realm": realm},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Keyed by email, not IP -- see accounts.lockout's docstring for why
        # this is a different control from the `auth` throttle scope above,
        # not a duplicate of it.
        locked, retry_after = lockout.locked_out(email)
        if locked:
            return Response(
                {
                    "detail": "Too many failed attempts. Try again later.",
                    "retry_after": retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        user = authenticate(request, username=email, password=params.validated_data["password"])
        if user is None:
            lockout.record_failure(email)
            # One message for wrong password and unknown address alike.
            return Response(
                {"detail": "That email and password do not match an account."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        lockout.record_success(email)

        if mfa.is_enabled(user):
            # Password verified, but the session is not authenticated yet --
            # `login()` runs only after `MfaVerifyView` accepts a code. The
            # pending marker lives in an otherwise-anonymous session, and
            # expires with it (five minutes: long enough to open an
            # authenticator app, short enough that an abandoned login does
            # not leave a verifiable-forever door open).
            request.session["mfa_pending_user_id"] = user.pk
            request.session.set_expiry(300)
            return Response({"mfa_required": True})

        login(request, user)
        accounts_sessions.track(request, user)
        return Response({"email": user.email, "display_name": user.display_name})


@extend_schema(request=None, responses={204: None})
class LogoutView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        logout(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignupSerializer(serializers.Serializer):
    email = serializers.EmailField()
    # No min_length here: that used to be a second, weaker floor (10) baked
    # into the field itself, independent of AUTH_PASSWORD_VALIDATORS (12, plus
    # similarity/common-password/numeric checks) -- a password could clear
    # this field and still be one the same settings module calls too weak to
    # log in with. validate() below is the one place password strength is
    # decided, so it is the only place that can drift from the real policy.
    password = serializers.CharField(trim_whitespace=False)
    # Asked outright rather than inferred from member count, because the two
    # postures genuinely disagree: a solo tenant gets INDIVIDUAL reporting with
    # no group floor, an organisation gets TEAM_ONLY with a floor of five, and
    # inferring from "one member so far" would misclassify every organisation
    # in the minutes between signup and inviting a second person.
    shape = serializers.ChoiceField(choices=Tenant.Shape.choices)
    # Required only for an organisation -- a solo tenant's name is the person's
    # own, which the SPA can default from the email without asking twice.
    organisation_name = serializers.CharField(max_length=200, required=False, allow_blank=True)

    def validate(self, data):
        if data["shape"] == Tenant.Shape.ORGANISATION and not data.get("organisation_name"):
            raise serializers.ValidationError(
                {"organisation_name": "Required when shape is 'organisation'."}
            )
        # UserAttributeSimilarityValidator checks the password against the
        # user's own fields, so it needs an (unsaved) instance carrying the
        # email -- passing None would skip that check silently rather than
        # raise, which is not the same guarantee as running it.
        candidate = User(email=data["email"])
        try:
            password_validation.validate_password(data["password"], user=candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": exc.messages}) from exc
        return data


class SignupResponseSerializer(serializers.Serializer):
    email = serializers.EmailField()
    display_name = serializers.CharField(allow_blank=True)
    tenant = serializers.CharField()


@extend_schema(request=SignupSerializer, responses=SignupResponseSerializer)
class SignupView(APIView):
    """Create an account and its first organisation in one step.

    Logs the person in immediately -- gating the product on a click through an
    inbox is the surest way to lose someone mid-signup -- and sends a
    verification email as a separate, non-blocking step. `email_verified_at`
    is on the record for whatever later needs to require it; nothing does yet.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        params = SignupSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        email = data["email"].strip().lower()

        # Signup is the one place in this API that must disclose whether an
        # address already has an account -- unlike login and password reset,
        # there is no oracle risk: the alternative is silently attaching a new
        # organisation to a stranger's existing account with no proof they
        # control it, which is worse than confirming the address is taken.
        if User.objects.filter(email__iexact=email).exists():
            return Response(
                {"detail": "An account with that email already exists."},
                status=status.HTTP_409_CONFLICT,
            )

        name = (
            data["organisation_name"].strip()
            if data["shape"] == Tenant.Shape.ORGANISATION
            else email.rsplit("@", 1)[0]
        )
        # The check above is the fast path; it still leaves a window between
        # "no such user" and provision()'s own create for two concurrent
        # signups of the same address to both pass. provision() re-checks
        # inside its atomic block and raises here for that race, so this is
        # the same 409 by a different route, not a new failure mode.
        try:
            provisioned = provisioning.provision(
                slug=provisioning.unique_slug(name),
                name=name,
                shape=data["shape"],
                owner_email=email,
                owner_password=data["password"],
            )
        except provisioning.EmailAlreadyRegistered:
            return Response(
                {"detail": "An account with that email already exists."},
                status=status.HTTP_409_CONFLICT,
            )

        # authenticate() rather than logging the freshly created object straight
        # in: two backends are configured (password + allauth's), and login()
        # needs to know which one to attribute the session to. authenticate()
        # is what sets that, and it re-verifies the very password just chosen
        # rather than trusting the object still in hand.
        authenticated = authenticate(request, username=email, password=data["password"])
        login(request, authenticated)
        accounts_sessions.track(request, authenticated)
        _send_verification_email(provisioned.user)

        return Response(
            {
                "email": provisioned.user.email,
                "display_name": provisioned.user.display_name,
                "tenant": provisioned.tenant.slug,
            },
            status=status.HTTP_201_CREATED,
        )


class VerifyEmailSerializer(serializers.Serializer):
    token = serializers.CharField()


class VerifyEmailResponseSerializer(serializers.Serializer):
    email = serializers.EmailField()
    verified = serializers.BooleanField()


@extend_schema(request=VerifyEmailSerializer, responses=VerifyEmailResponseSerializer)
class VerifyEmailView(APIView):
    """Confirm an address from the link sent at signup. Idempotent."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        params = VerifyEmailSerializer(data=request.data)
        params.is_valid(raise_exception=True)

        try:
            user = verification.verify(params.validated_data["token"])
        except verification.VerificationInvalid as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({"email": user.email, "verified": True})


class MfaVerifySerializer(serializers.Serializer):
    code = serializers.CharField(max_length=32)


@extend_schema(request=MfaVerifySerializer, responses=SessionSerializer)
class MfaVerifyView(APIView):
    """Completes a login `LoginView` parked at `{"mfa_required": true}`."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        params = MfaVerifySerializer(data=request.data)
        params.is_valid(raise_exception=True)

        user_id = request.session.get("mfa_pending_user_id")
        if not user_id:
            return Response(
                {"detail": "No sign-in is waiting for a code."}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            user = User.objects.get(pk=user_id, is_active=True)
        except User.DoesNotExist:
            del request.session["mfa_pending_user_id"]
            return Response(
                {"detail": "No sign-in is waiting for a code."}, status=status.HTTP_400_BAD_REQUEST
            )

        if not mfa.verify_login_code(user, params.validated_data["code"]):
            return Response({"detail": "Invalid code."}, status=status.HTTP_400_BAD_REQUEST)

        del request.session["mfa_pending_user_id"]
        # The password step already authenticated this user in LoginView;
        # only one local backend is configured for password login, so it is
        # named explicitly here rather than re-deriving it from a second
        # authenticate() call the code has already replaced.
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        accounts_sessions.track(request, user)
        return Response({"email": user.email, "display_name": user.display_name})


class MfaStatusSerializer(serializers.Serializer):
    totp_enabled = serializers.BooleanField()


@extend_schema(responses=MfaStatusSerializer)
class MfaStatusView(APIView):
    throttle_scope = "settings_write"

    def get(self, request):
        return Response({"totp_enabled": mfa.is_enabled(request.user)})


class TotpActivateRequestSerializer(serializers.Serializer):
    # Omitted on the first call: the caller is asking for a secret to show a
    # QR code / manual-entry string for. Present on the second call, once the
    # authenticator app has produced a code to confirm against it.
    code = serializers.CharField(max_length=32, required=False, allow_blank=True)


class TotpProvisioningSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    secret = serializers.CharField(required=False)
    otpauth_url = serializers.CharField(required=False)


@extend_schema(request=TotpActivateRequestSerializer, responses=TotpProvisioningSerializer)
class TotpActivateView(APIView):
    """Two calls, one endpoint: without a code, issue a provisioning secret;
    with a code, confirm it and persist the authenticator."""

    throttle_scope = "settings_write"

    def post(self, request):
        if mfa.is_enabled(request.user):
            return Response(
                {"detail": "TOTP is already enabled. Deactivate it before re-enrolling."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        params = TotpActivateRequestSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        code = params.validated_data.get("code")

        if not code:
            secret = mfa.provisioning_secret()
            return Response(
                {
                    "enabled": False,
                    "secret": secret,
                    "otpauth_url": mfa.otpauth_url(request.user.email, secret),
                }
            )

        if not mfa.confirm(request, request.user, code):
            return Response({"detail": "Invalid code."}, status=status.HTTP_400_BAD_REQUEST)

        record_for_user(request, Action.MFA_TOTP_ENABLED, "Authenticator", target_id="totp")
        return Response({"enabled": True})


@extend_schema(request=None, responses=TotpProvisioningSerializer)
class TotpDeactivateView(APIView):
    throttle_scope = "settings_write"

    def post(self, request):
        removed = mfa.deactivate(request.user)
        if removed:
            record_for_user(request, Action.MFA_TOTP_DISABLED, "Authenticator", target_id="totp")
        return Response({"enabled": False})


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(trim_whitespace=False)
    new_password = serializers.CharField(trim_whitespace=False)

    def validate(self, data):
        try:
            password_validation.validate_password(data["new_password"], user=self.context["user"])
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"new_password": exc.messages}) from exc
        return data


@extend_schema(request=ChangePasswordSerializer, responses={204: None})
class ChangePasswordView(APIView):
    """Changing a password revokes every other session on the account --
    the whole point of a password change after a suspected leak is that a
    session opened with the old, compromised one stops working."""

    throttle_scope = "settings_write"

    def post(self, request):
        params = ChangePasswordSerializer(data=request.data, context={"user": request.user})
        params.is_valid(raise_exception=True)
        data = params.validated_data

        if not request.user.check_password(data["current_password"]):
            return Response(
                {"detail": "Current password is incorrect."}, status=status.HTTP_400_BAD_REQUEST
            )

        request.user.set_password(data["new_password"])
        request.user.save(update_fields=["password"])

        revoked = accounts_sessions.revoke_all(
            request.user, keep_session_key=request.session.session_key
        )
        record_for_user(
            request,
            Action.PASSWORD_CHANGED,
            "User",
            target_id=str(request.user.pk),
            after={"other_sessions_revoked": revoked},
        )
        # The session that just authenticated this request survives -- Django
        # would otherwise log the caller out of the tab that just succeeded.
        login(request, request.user, backend="django.contrib.auth.backends.ModelBackend")
        return Response(status=status.HTTP_204_NO_CONTENT)


class UserSessionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    last_seen_at = serializers.DateTimeField()
    user_agent = serializers.CharField(allow_blank=True)
    ip_address = serializers.CharField(allow_null=True)
    current = serializers.BooleanField()


class UserSessionListSerializer(serializers.Serializer):
    # Not `SessionListSerializer` -- `analytics.serializers` already has one
    # for a tenant's session-activity list, a different resource entirely,
    # and drf-spectacular collapses two classes with the same name into one
    # broken OpenAPI component.
    sessions = UserSessionSerializer(many=True)


@extend_schema(responses=UserSessionListSerializer)
class SessionListView(APIView):
    throttle_scope = "settings_write"

    def get(self, request):
        current_key = request.session.session_key
        rows = UserSession.objects.filter(user=request.user).order_by("-last_seen_at")
        return Response(
            {
                "sessions": [
                    {
                        "id": row.pk,
                        "created_at": row.created_at,
                        "last_seen_at": row.last_seen_at,
                        "user_agent": row.user_agent,
                        "ip_address": row.ip_address,
                        "current": row.session_key == current_key,
                    }
                    for row in rows
                ]
            }
        )


class SessionDetailView(APIView):
    throttle_scope = "settings_write"

    def delete(self, request, session_id, **kwargs):
        try:
            row = UserSession.objects.get(pk=session_id, user=request.user)
        except UserSession.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)

        was_current = row.session_key == request.session.session_key
        accounts_sessions.revoke(row)
        record_for_user(
            request,
            Action.SESSION_REVOKED,
            "UserSession",
            target_id=str(session_id),
            after={"was_current": was_current},
        )
        if was_current:
            # accounts_sessions.revoke() already deleted the underlying
            # Session row and its cache entry, but *this* request's
            # `request.session` object still holds that now-deleted key in
            # memory. Left alone, Django's session middleware would try to
            # UPDATE a row that no longer exists at the end of this very
            # request and raise SessionInterrupted. flush() detaches this
            # request from the dead key and starts a fresh anonymous one, the
            # same way logging out does.
            request.session.flush()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _send_verification_email(user: User) -> None:
    token = verification.issue_token(user)
    link = f"{settings.PUBLIC_BASE_URL.rstrip('/')}/verify-email?token={token}"
    mail.send(
        to=user.email,
        subject="Confirm your email",
        body=f"Confirm your email address to finish setting up Tokenomics:\n\n{link}\n\n"
        "This link expires in 48 hours.",
    )
