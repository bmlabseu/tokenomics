"""Tenancy, identity and consent. Control-plane data; facts live in ClickHouse."""

from __future__ import annotations

import hashlib
import secrets

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.utils import timezone


class Tenant(models.Model):
    """A customer organisation."""

    class Shape(models.TextChoices):
        # One person, no team concept. A default policy built for a 200-person
        # org -- team_only reporting, a group floor of 5 -- suppresses every
        # row for a tenant this small, so the founder's own dashboard would be
        # empty. Asked once, at signup, rather than inferred from member count,
        # because a solo tenant that later grows should keep the posture it
        # chose, not have it silently flip under it.
        SOLO = "solo", "Solo"
        ORGANISATION = "organisation", "Organisation"

    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=200)

    # Blank for tenants created before this field existed (management commands,
    # the demo seed) -- they keep whatever policy they were given explicitly,
    # rather than being reclassified by a guess.
    shape = models.CharField(max_length=20, choices=Shape.choices, blank=True)

    # Claude organisation UUID, as reported by the CLI in `organization.id`.
    # Populated on first telemetry receipt and used to sanity-check that the
    # ingest key is being used by the org it was issued to.
    anthropic_org_id = models.UUIDField(null=True, blank=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.slug


class DataPolicy(models.Model):
    """Per-tenant privacy and retention configuration.

    This exists as data rather than as deploy-time config because the answer is
    genuinely different per customer: a Dutch tenant with a works council
    agreement and a US startup have different retention limits and different
    tolerances for individual-level reporting, and neither should require a
    code change.
    """

    class Granularity(models.TextChoices):
        # Reporting is per named developer.
        INDIVIDUAL = "individual", "Individual"
        # Reporting is per team, with a minimum group size enforced at query
        # time so a "team" of one cannot be used to single someone out. This is
        # what most EU works councils will actually agree to.
        TEAM_ONLY = "team_only", "Team only"

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="policy")

    reporting_granularity = models.CharField(
        max_length=20, choices=Granularity.choices, default=Granularity.TEAM_ONLY
    )
    # Queries grouped below this many distinct developers return suppressed
    # cells rather than values. Ignored when granularity is INDIVIDUAL.
    min_group_size = models.PositiveSmallIntegerField(default=5)

    # Retention, in three grains, each capped by its tables' own ClickHouse TTL
    # -- `tenants.retention.MAX_DAYS` derives the cap and the serializer refuses
    # anything above it. Storing a longer number would be storing a promise the
    # storage layer overrides, and a retention figure the product displays has
    # to be the one the data actually obeys.
    #
    # Every default equals its ceiling, so `enforce_retention` deletes nothing
    # anywhere until somebody deliberately shortens one.
    raw_event_retention_days = models.PositiveIntegerField(default=90)
    rollup_retention_days = models.PositiveIntegerField(default=1095)
    # One row per request, carrying a developer identity: the finest grain at
    # which we hold personal data, and the grain a works council asks about.
    # Separate from the raw stream because the dashboards read these, so
    # shortening it costs history a customer can see rather than an audit trail
    # only we read.
    fact_retention_days = models.PositiveIntegerField(default=400)

    # Opt-in switches that widen what the pipeline stores. Each maps to a
    # Claude Code env var we would then push through managed settings.
    collect_file_paths = models.BooleanField(default=True)
    hash_file_paths = models.BooleanField(default=False)
    collect_tool_details = models.BooleanField(default=False)  # OTEL_LOG_TOOL_DETAILS
    collect_prompts = models.BooleanField(default=False)  # OTEL_LOG_USER_PROMPTS

    # Which lines an agent changed, as line numbers -- never content.
    #
    # Off by default and opt-in per organisation, because it is a finer-grained
    # record of a person's work than anything else here: "the agent wrote lines
    # 40-44 and you wrote 45-70" is a claim about an individual's contribution,
    # and an organisation should choose it rather than discover it. Enabling it
    # sets TOKENOMICS_LINE_ATTRIBUTION on the agent, so nothing is collected until the
    # policy says so.
    collect_line_attribution = models.BooleanField(default=False)

    # Which repositories the pipeline records context for at all.
    #
    # Developers use one machine for company work and their own projects, and
    # the ingest key does not stop at the office door. These two decide whether
    # a repository outside the organisation's own is measured or refused at the
    # boundary -- see vcs.scoping for the three categories and why the
    # unknown-remote rule needs a connected VCS before it means anything.
    #
    # Refusing costs no money and breaks no reconciliation: the cost stream
    # carries no repository, so the spend still lands, binned to `__unscoped__`
    # rather than to a repository name. What is refused is the record of *what*
    # the person was working on.
    #
    # Off by default for an organisation. `tenants.signals` turns both on for a
    # SOLO tenant, where the local checkout is the product rather than someone
    # else's private business.
    collect_local_repos = models.BooleanField(default=False)
    collect_unknown_repos = models.BooleanField(default=False)

    # Extra repo-key globs counted as the organisation's own, for repositories
    # no webhook has reported yet: `github.com/acme/*`, `gitlab.acme.com/*`.
    # Owners are derived from observed repositories automatically; this is the
    # manual escape hatch for a repo with no PR activity, and for a fork whose
    # owner is a person rather than the org.
    repo_allow = ArrayField(models.CharField(max_length=255), default=list, blank=True)

    # Free-text record of the legal basis, so it is visible in the product and
    # in support conversations rather than buried in a signed PDF somewhere.
    lawful_basis_note = models.TextField(blank=True)
    works_council_approved_at = models.DateTimeField(null=True, blank=True)


class IngestKey(models.Model):
    """A write-only credential handed to a tenant's developer machines.

    This key ends up in managed-settings.json on every laptop in the customer's
    engineering org. Treat it as semi-public: it is not a secret in any
    meaningful sense, so it must grant nothing except append.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="ingest_keys")
    label = models.CharField(max_length=100)

    # Displayed in the UI so an admin can tell two keys apart without being
    # shown either one in full.
    prefix = models.CharField(max_length=12, db_index=True)
    # Only the hash is stored. A leaked database must not yield working keys.
    key_hash = models.CharField(max_length=64, unique=True)

    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, tenant: Tenant, label: str) -> tuple[IngestKey, str]:
        """Create a key and return it with the one and only plaintext copy."""
        raw = f"al_{secrets.token_urlsafe(32)}"
        key = cls.objects.create(
            tenant=tenant,
            label=label,
            prefix=raw[:12],
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
        )
        return key, raw

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


class Team(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="teams")
    # Must match the `team.id` value pushed via OTEL_RESOURCE_ATTRIBUTES, which
    # is how telemetry arrives pre-tagged with org structure.
    external_id = models.CharField(max_length=100)
    name = models.CharField(max_length=200)
    cost_center = models.CharField(max_length=100, blank=True)

    # Per-team override of the organisation's line-attribution setting.
    #
    # NULL inherits. A team lead can decline for their team even where the
    # organisation allows it, and cannot enable it where the organisation does
    # not -- a policy that only ratchets one way is the one a works council will
    # accept. `line_attribution_allowed` enforces that direction.
    collect_line_attribution = models.BooleanField(null=True, blank=True, default=None)

    class Meta:
        unique_together = [("tenant", "external_id")]


class Developer(models.Model):
    """One human, across every identity system they appear in.

    Identity resolution is the quiet hard problem here. The same person shows up
    as a Claude account UUID in metrics, an OAuth email in events, a git author
    email in commits (often a different address), and a GitHub login in PRs.
    Getting this wrong does not produce an error -- it produces a dashboard that
    splits one developer into four and silently understates everyone.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="developers")
    display_name = models.CharField(max_length=200, blank=True)
    team = models.ForeignKey(Team, null=True, blank=True, on_delete=models.SET_NULL)

    # Set when a developer exercises an objection/erasure right. Their facts are
    # retained in aggregate but never surfaced individually.
    excluded_from_reporting = models.BooleanField(default=False)

    # How this person's agent usage is paid for, as the vendor reports it.
    #
    # A seat plan has already paid for the tokens, so pricing them yields a
    # comparison figure and not an invoice line. Both answers are wanted: fold
    # seat usage into metered spend and the total matches no invoice; drop it
    # and "is this seat being used" becomes unanswerable. So it is counted and
    # labelled, never silently merged.
    #
    # Populated from the vendor, not guessed: Anthropic's Claude Code usage
    # report carries customer_type and subscription_type per actor.
    billing_mode = models.CharField(
        max_length=16,
        choices=[
            ("metered", "Metered"),
            ("subscription", "Subscription seat"),
            ("committed", "Committed spend"),
            ("unknown", "Unknown"),
        ],
        default="unknown",
    )
    # Which plan tier, when the vendor says. Free text: vendors disagree and a
    # choices list would reject a tier we have not seen yet.
    billing_plan = models.CharField(max_length=32, blank=True)
    billing_observed_at = models.DateTimeField(null=True, blank=True)

    # A portrait for the people views. Deliberately a plain path we serve
    # ourselves, and deliberately not fetched from the VCS provider: resolving
    # an avatar from GitHub would tell GitHub who appears on this dashboard,
    # which is exactly the sort of quiet disclosure the product exists to avoid.
    # Empty is the normal state -- the UI falls back to initials.
    avatar_url = models.CharField(max_length=300, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)


class DeveloperIdentity(models.Model):
    """One (kind, value) pair belonging to a Developer."""

    class Kind(models.TextChoices):
        ANTHROPIC_ACCOUNT = "anthropic_account", "Anthropic account UUID"
        ANTHROPIC_EMAIL = "anthropic_email", "Anthropic OAuth email"
        GIT_EMAIL = "git_email", "Git author email"
        VCS_LOGIN = "vcs_login", "VCS login"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    developer = models.ForeignKey(Developer, on_delete=models.CASCADE, related_name="identities")
    kind = models.CharField(max_length=32, choices=Kind.choices)
    value = models.CharField(max_length=320)

    # False when the link was inferred (for example by matching a git email to
    # an Anthropic email) rather than confirmed by an admin or by SSO. Inferred
    # links are usable but reversible, and the UI should say so.
    confirmed = models.BooleanField(default=False)

    class Meta:
        unique_together = [("tenant", "kind", "value")]
        indexes = [models.Index(fields=["tenant", "kind", "value"])]


class AnthropicConnection(models.Model):
    """Anthropic API credentials for the zero-touch usage pull.

    This is the fastest path to value: one key from the customer yields daily
    per-developer token, cost, session, commit and PR counts with no change on
    any developer machine. It is also the coarsest -- daily buckets, no repo, no
    branch, no PR identity -- so it complements the OTel stream rather than
    replacing it, and doubles as a reconciliation source for the CLI's
    client-side cost estimates.
    """

    class Flavor(models.TextChoices):
        UNKNOWN = "unknown", "Not yet detected"
        # Admin key against /v1/organizations/usage_report/claude_code.
        ADMIN = "admin", "Admin API"
        # Analytics key (read:analytics) against the Enterprise Analytics API.
        # The only source of authoritative per-user Claude Code dollars.
        ENTERPRISE = "enterprise", "Enterprise Analytics API"
        # Authenticates but reports nothing -- typically a subscription or
        # OAuth-seat organisation. Distinct from UNKNOWN so the UI can say why.
        NO_DATA = "no_data", "Authenticated, no data available"

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="anthropic")

    # Encrypt at rest -- django-fernet-fields or a KMS-backed field. A plain
    # CharField here would put org-wide credentials in cleartext.
    admin_key_encrypted = models.BinaryField(null=True, blank=True)
    # Separate credential with a different scope; an Admin key will not open the
    # Analytics API and vice versa.
    analytics_key_encrypted = models.BinaryField(null=True, blank=True)

    api_flavor = models.CharField(max_length=16, choices=Flavor.choices, default=Flavor.UNKNOWN)
    detected_at = models.DateTimeField(null=True, blank=True)

    last_synced_date = models.DateField(null=True, blank=True)
    last_enterprise_synced_date = models.DateField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)

    @property
    def has_admin_key(self) -> bool:
        return bool(self.admin_key_encrypted)

    @property
    def has_analytics_key(self) -> bool:
        return bool(self.analytics_key_encrypted)

    def touch(self, *, enterprise: bool = False) -> None:
        field = "last_enterprise_synced_date" if enterprise else "last_synced_date"
        setattr(self, field, timezone.now().date())
        self.last_error = ""
        self.last_error_at = None
        self.save(update_fields=[field, "last_error", "last_error_at"])

    def record_error(self, message: str) -> None:
        self.last_error = message[:2000]
        self.last_error_at = timezone.now()
        self.save(update_fields=["last_error", "last_error_at"])

    def record_flavor(self, flavor: str) -> None:
        self.api_flavor = flavor
        self.detected_at = timezone.now()
        self.save(update_fields=["api_flavor", "detected_at"])


class DeveloperPlan(models.Model):
    """A developer's billing arrangement over a period, as a history.

    `Developer.billing_mode` records only what is true now, so a mid-month plan
    change silently restates every earlier month: a person who moved from Pro to
    Max on the 20th would have the whole year billed at Max. Dated rows fix that
    the same way team enrollment does -- the row in force at a moment is the
    answer for that moment, and nothing rewrites the past.

    The tier in particular has to be declared rather than detected. Anthropic's
    usage report reports `subscription_type` as team or enterprise and nothing
    else, so Max 5x, Max 20x and Pro are indistinguishable in telemetry, and a
    personal seat is not in an organisation for an admin API to report at all.
    Somebody has to say which it is, and this is where they say it.
    """

    class Source(models.TextChoices):
        # Read from a vendor usage report: authoritative for team/enterprise.
        VENDOR = "vendor", "Vendor report"
        # Declared by an admin. The only way a Max tier is ever known.
        ADMIN = "admin", "Set by an administrator"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="developer_plans")
    developer = models.ForeignKey(Developer, on_delete=models.CASCADE, related_name="plans")

    billing_mode = models.CharField(max_length=16, default="unknown")
    plan = models.CharField(max_length=32, blank=True)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.VENDOR)

    valid_from = models.DateTimeField()
    # Exclusive, and null while current. A successor's valid_from is this row's
    # valid_to, so the history neither overlaps nor leaves a gap.
    valid_to = models.DateTimeField(null=True, blank=True)

    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "developer", "valid_from"]),
            models.Index(fields=["tenant", "valid_from"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(valid_to__isnull=True)
                | models.Q(valid_to__gt=models.F("valid_from")),
                name="tenants_developerplan_window_ordered",
            ),
            # One open row per developer: two would make "the plan now"
            # ambiguous, and every seat total would depend on row order.
            models.UniqueConstraint(
                fields=["developer"],
                condition=models.Q(valid_to__isnull=True),
                name="tenants_developerplan_one_current",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.developer_id}:{self.plan or self.billing_mode}"


def line_attribution_allowed(tenant, team=None) -> bool:
    """Whether line numbers may be collected for this team.

    The organisation sets a ceiling and a team may only lower it. A team that
    opts in where the organisation has not would let a lead grant a permission
    the organisation never agreed to.
    """
    if not getattr(tenant.policy, "collect_line_attribution", False):
        return False
    if team is None or team.collect_line_attribution is None:
        return True
    return bool(team.collect_line_attribution)
