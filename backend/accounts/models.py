"""Users, memberships and login routing.

A `User` signs in to Tokenomics; a `Developer` (in tenants) is someone whose usage we
measure. Most developers never log in.
"""

from __future__ import annotations

import hashlib
import secrets

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from tenants.models import Team, Tenant


class UserManager(BaseUserManager["User"]):
    use_in_migrations = True

    def _create(self, email: str, password: str | None, **extra) -> User:
        if not email:
            raise ValueError("Email is required")
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email: str, password: str | None = None, **extra) -> User:
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create(email, password, **extra)

    def create_superuser(self, email: str, password: str, **extra) -> User:
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        return self._create(email, password, **extra)


class User(AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True)
    display_name = models.CharField(max_length=200, blank=True)

    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)

    # Null until the address is confirmed. The account is usable before then --
    # signup logs the person straight in, because gating the whole product on a
    # click through an inbox is the surest way to lose a trial -- but this is
    # the record that a mandatory-verification policy has something to check.
    email_verified_at = models.DateTimeField(null=True, blank=True)

    # The measured person this login belongs to. Most developers never log in,
    # so it is nullable and late; identity resolution fills it when an email in
    # the spine matches. This is the edge that powers the GDPR self-access
    # carve-out in analytics.queries.Scope: a member can always see their own
    # measured data even under a team-only reporting policy.
    developer = models.OneToOneField(
        "tenants.Developer",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="login_user",
    )

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []

    class Meta:
        constraints = [
            # `Victor@acme.com` and `victor@acme.com` must not be two accounts.
            # EmailField's unique=True is case-sensitive on PostgreSQL.
            models.UniqueConstraint(Lower("email"), name="user_email_ci_unique"),
        ]

    def __str__(self) -> str:
        return self.email

    @property
    def domain(self) -> str:
        return self.email.rsplit("@", 1)[-1].lower()


class Role(models.TextChoices):
    """What a member can see. DataPolicy.reporting_granularity is the ceiling;
    a TEAM_ONLY tenant yields no per-developer rows to anyone, OWNER included."""

    OWNER = "owner", "Owner"
    ADMIN = "admin", "Admin"
    TEAM_LEAD = "team_lead", "Team lead"
    MEMBER = "member", "Member"
    BILLING = "billing", "Billing"


# The floor half of "policy is a ceiling, role is a floor". Named here, once,
# because it used to be hand-rolled identically in two places -- this tuple and
# analytics.queries.Scope.individuals_allowed -- which is exactly the shape of
# bug that survives a role being added later and updated in only one of them.
INDIVIDUAL_VISIBILITY_ROLES = frozenset({Role.OWNER, Role.ADMIN, Role.TEAM_LEAD})


class Membership(models.Model):
    """A user's role within one tenant. Not one-to-one: consultants and support
    staff work across several."""

    class Source(models.TextChoices):
        INVITE = "invite", "Invitation"
        OIDC = "oidc", "OIDC just-in-time"
        SAML = "saml", "SAML just-in-time"
        SCIM = "scim", "SCIM provisioning"
        # Self-serve signup, where this membership is also the tenant's first
        # -- the person who created the organisation, as its owner.
        SIGNUP = "signup", "Signup"
        # `provision_tenant`: an operator setting up a design partner by hand,
        # before self-serve signup is the only path in.
        MANUAL = "manual", "Manually provisioned"

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.MEMBER)

    # Scopes a TEAM_LEAD. Null for every other role.
    team = models.ForeignKey(Team, null=True, blank=True, on_delete=models.SET_NULL)

    source = models.CharField(max_length=10, choices=Source.choices, default=Source.INVITE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "tenant"], name="one_membership_per_tenant"),
        ]
        indexes = [models.Index(fields=["tenant", "role"])]

    def __str__(self) -> str:
        return f"{self.user.email} @ {self.tenant.slug} ({self.role})"

    @property
    def can_change_policy(self) -> bool:
        # Owner-only: administering the product and widening what it reports
        # about people are deliberately different powers.
        return self.role == Role.OWNER

    @property
    def can_see_individuals(self) -> bool:
        return self.role in INDIVIDUAL_VISIBILITY_ROLES

    @property
    def scoped_team_id(self) -> str | None:
        """The team this membership is restricted to, or None for org-wide.

        `team` is set on the model for every role, not enforced as TEAM_LEAD-only
        at the database layer -- so this is the one place that turns "a team FK
        happens to be set" into "this membership is team-restricted". Reading
        `self.team_id` directly anywhere else risks restricting an owner or
        admin to one team the moment their row happens to carry one, which
        would be a much quieter bug than a team_lead seeing too much.

        Returns `Team.external_id`, not the Postgres primary key: ClickHouse's
        `team_id` column is populated from the `team.id` OTel resource
        attribute, which is what `external_id` was defined to match. The PK
        and the external id are different strings for the same team, and
        filtering ClickHouse by the wrong one does not error -- it just quietly
        matches nothing, which reads as "this team has no data" rather than
        the bug it actually is.
        """
        if self.role != Role.TEAM_LEAD or self.team_id is None:
            return None
        return self.team.external_id


class TenantDomain(models.Model):
    """An email domain a tenant has proven it controls.

    Drives home-realm discovery. Unverified domains never route, or claiming
    gmail.com would hijack logins.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="domains")
    domain = models.CharField(max_length=253, unique=True)

    verification_token = models.CharField(max_length=64)
    verified_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("domain"), name="tenant_domain_ci_unique"),
        ]

    @property
    def dns_record(self) -> str:
        return f"tokenomics-verification={self.verification_token}"

    @property
    def is_verified(self) -> bool:
        return self.verified_at is not None


# IdP configuration lives in the cloud plugin, not here. Open: TenantDomain and
# accounts.auth_registry. Paid: enforced SSO, SCIM, JIT roles, audit.


class ReadApiKey(models.Model):
    """Read-only credential for a customer's own BI tool.

    Separate namespace from ingest keys so neither can do the other's job.
    """

    PREFIX = "al_read_"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="read_keys")
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    label = models.CharField(max_length=100)

    prefix = models.CharField(max_length=16, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)

    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # Null means "never expires". Optional at issue time -- a key minted for a
    # long-lived BI integration has no reason to expire, but one handed to a
    # contractor for a two-week engagement should not need a human to
    # remember to come back and revoke it.
    expires_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(
        cls,
        tenant: Tenant,
        label: str,
        created_by: User | None = None,
        expires_at=None,
    ) -> tuple[ReadApiKey, str]:
        raw = f"{cls.PREFIX}{secrets.token_urlsafe(32)}"
        key = cls.objects.create(
            tenant=tenant,
            label=label,
            created_by=created_by,
            prefix=raw[: len(cls.PREFIX) + 6],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=expires_at,
        )
        return key, raw

    @property
    def is_active(self) -> bool:
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > timezone.now()

    def revoke(self) -> None:
        """Revoke now, and evict the positive auth cache immediately -- without
        this, a key kept alive in cache would keep authenticating for up to
        `authentication.POSITIVE_TTL` after the row says it should not."""
        # Imported here, not at module scope: authentication.py imports this
        # model, and a top-level import back would be a cycle.
        from accounts import authentication

        self.revoked_at = timezone.now()
        self.save(update_fields=["revoked_at"])
        authentication.invalidate(self.key_hash)


class UserSession(models.Model):
    """A queryable index over `django.contrib.sessions`.

    That table's `session_data` column is an opaque, serialised blob --
    "every session belonging to user X" is unanswerable from it directly, so
    this row is written (`accounts.sessions.track`) the moment a session
    authenticates and is the thing `GET /auth/sessions` actually lists.
    Revoking deletes both this row and the underlying `Session` row together
    (`accounts.sessions.revoke`); the two must never drift, or a "revoked"
    session in this table would still be live, or a live one would be
    invisible to the person trying to revoke it.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="sessions")
    session_key = models.CharField(max_length=40, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    user_agent = models.CharField(max_length=300, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["user"])]

    def __str__(self) -> str:
        return f"{self.user.email}:{self.session_key[:8]}"
