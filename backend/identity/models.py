"""The identity spine, modelled on Apache DevLake's crossdomain layer.

`Account` is one identity as observed in one source; `User` is the person;
`UserAccount` joins them with the primary key on the account, so resolution is
a function and not a graph. Identity resolution is a person-side problem only --
a production agent's identity is declared, so nothing here applies to it.
"""

from __future__ import annotations

from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower

from tenants.models import Developer, Team, Tenant

# Spend from an account nobody could resolve. It stays in the org total under
# this key rather than disappearing, and it is never merged into a person.
UNASSIGNED = "__unassigned__"


class Method(models.TextChoices):
    """The rungs of the resolution ladder, strongest first."""

    MANUAL = "manual", "Confirmed by an admin"
    VCS_COMMIT_PAIR = "vcs_commit_pair", "VCS commit-author pairing"
    SAML_EXTERNAL = "saml_external", "SAML external identity"
    NOREPLY = "noreply", "Provider noreply address"
    EXACT_EMAIL = "exact_email", "Exact email match"
    LOCAL_PART = "local_part", "Local-part heuristic"


CONFIDENCE = {
    Method.MANUAL: 1.0,
    Method.VCS_COMMIT_PAIR: 1.0,
    Method.SAML_EXTERNAL: 1.0,
    Method.NOREPLY: 0.9,
    Method.EXACT_EMAIL: 0.85,
    Method.LOCAL_PART: 0.4,
}


class Account(models.Model):
    """One identity as observed in one source. Many per person."""

    class Kind(models.TextChoices):
        EMAIL = "email", "Email address"
        VCS_LOGIN = "vcs_login", "VCS login"
        SSO_SUBJECT = "sso_subject", "SSO subject"
        ANTHROPIC_ACCOUNT = "anthropic_account", "Anthropic account UUID"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="identity_accounts")

    # {source}:{Type}:{connection_id}:{pk}. See identity.didgen.
    domain_id = models.CharField(max_length=400)
    # Blank for email accounts: an address is not specific to a provider, and
    # scoping it by one would split a person per system they appear in.
    source = models.CharField(max_length=32, blank=True)
    connection_id = models.PositiveIntegerField(default=0)

    kind = models.CharField(max_length=24, choices=Kind.choices)
    value = models.CharField(max_length=320)

    # DevLake carries both on the account. They double as the record of a
    # pairing: an email account whose user_name is set was paired with a login.
    email = models.CharField(max_length=320, blank=True)
    user_name = models.CharField(max_length=200, blank=True)
    full_name = models.CharField(max_length=200, blank=True)
    organization = models.CharField(max_length=200, blank=True)

    # Which rung asserted the pairing above, so the ladder can tell an
    # authoritative pair from a guess.
    pair_method = models.CharField(max_length=24, choices=Method.choices, blank=True)

    is_bot = models.BooleanField(default=False)

    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # Case-insensitive, or Victor@ and victor@ become two people.
            models.UniqueConstraint(
                "tenant",
                "source",
                "kind",
                Lower("value"),
                name="identity_account_unique",
            ),
            models.UniqueConstraint(
                fields=["tenant", "domain_id"], name="identity_account_domain_id"
            ),
        ]
        indexes = [
            models.Index(fields=["tenant", "kind", "value"]),
            models.Index(fields=["tenant", "is_bot"]),
        ]

    def __str__(self) -> str:
        return self.domain_id


class User(models.Model):
    """The canonical person. One per human."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="identity_users")
    name = models.CharField(max_length=200, blank=True)
    primary_email = models.CharField(max_length=320, blank=True)

    # Facts still carry a Developer foreign key. One row each, linked, until
    # those columns move to this table.
    developer = models.OneToOneField(
        Developer, null=True, blank=True, on_delete=models.SET_NULL, related_name="identity_user"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "tenant",
                Lower("primary_email"),
                condition=~Q(primary_email=""),
                name="identity_user_primary_email",
            )
        ]

    def __str__(self) -> str:
        return self.primary_email or self.name or f"user:{self.pk}"


class UserAccount(models.Model):
    """The join between an account and a person.

    Primary key on the account, not on the pair: an account resolves to at most
    one user, which makes resolution a function rather than a graph and is what
    keeps identity merging tractable.
    """

    account = models.OneToOneField(
        Account, primary_key=True, on_delete=models.CASCADE, related_name="link"
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="accounts")

    method = models.CharField(max_length=24, choices=Method.choices)
    confidence = models.FloatField()
    # Inferred links are usable but reversible; splitting must always be possible.
    confirmed = models.BooleanField(default=False)
    evidence = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["user", "method"])]


class TeamUser(models.Model):
    """Date-ranged team enrollment.

    A plain join gets history wrong: a developer who moves team in March must
    keep February's spend on February's team, so the team is resolved as of the
    fact's timestamp and never as of now. The idea is GrimoireLab's; the code is
    not.
    """

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="enrollments")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="enrollments")

    valid_from = models.DateTimeField()
    valid_to = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "valid_from"], name="identity_teamuser_unique"),
            models.CheckConstraint(
                condition=Q(valid_to__isnull=True) | Q(valid_to__gt=F("valid_from")),
                name="identity_teamuser_range",
            ),
        ]
        indexes = [models.Index(fields=["user", "valid_from"])]

    def covers(self, when) -> bool:
        return self.valid_from <= when and (self.valid_to is None or when < self.valid_to)


class VerifiedDomain(models.Model):
    """An email domain the tenant has proved it controls.

    The local-part heuristic runs on these and nowhere else; matching `victor@`
    across two unrelated domains is a guess, not evidence.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="verified_domains")
    domain = models.CharField(max_length=253)
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "tenant", Lower("domain"), name="identity_verified_domain_unique"
            )
        ]

    @property
    def is_verified(self) -> bool:
        return self.verified_at is not None


class UnresolvedIdentity(models.Model):
    """An account the ladder could not place, with what it saw while trying.

    Its spend still counts in org totals, under UNASSIGNED. A proposal is
    recorded but never applied on its own -- a weak rung proposes, a human
    confirms.
    """

    account = models.OneToOneField(
        Account, primary_key=True, on_delete=models.CASCADE, related_name="unresolved"
    )
    evidence = models.JSONField(default=dict, blank=True)

    proposed_user = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="proposals"
    )
    proposed_method = models.CharField(max_length=24, choices=Method.choices, blank=True)
    proposed_confidence = models.FloatField(null=True, blank=True)

    attempts = models.PositiveIntegerField(default=0)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
