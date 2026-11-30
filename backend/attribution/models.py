"""Attribution rules as configuration, and the accounting objects around them.

The ladder used to be an ordered first-match list hardcoded in Python, with the
confidence grade of each rung hardcoded next to it. Here it is per-tenant data:
an ordered `AttributionRuleSet`, immutable and versioned, whose rules each
declare the grade they emit.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from attribution.buckets import UNALLOCATED
from attribution.conditions import RuleError, validate
from tenants.models import Tenant

# Work can begin before a PR exists -- the branch is cut, the agent runs, the PR
# is opened afterwards. Without a lookback the entire pre-PR effort, which is
# usually most of it, is dropped and every PR looks suspiciously cheap.
DEFAULT_LOOKBACK = timedelta(days=14)

# After merge the branch is dead, but a session already in flight can still emit
# for a few minutes.
DEFAULT_GRACE = timedelta(hours=1)


class Immutable(RuntimeError):
    """An attempt to mutate a versioned or closed record."""


class PeriodClosed(RuntimeError):
    """A write aimed at a period that has been closed.

    After close a correction is never a mutation: it is an appended reversal
    plus a re-entry (FOCUS's Ledger correction style).
    """


class Grade(models.TextChoices):
    EXACT = "exact", "Exact"
    INFERRED_STRONG = "inferred_strong", "Inferred (strong)"
    INFERRED_WEAK = "inferred_weak", "Inferred (weak)"


# The numeric confidence a grade writes onto a link. Identical to the values the
# hardcoded ladder emitted, which is what makes the refactor behaviour-preserving.
GRADE_CONFIDENCE = {
    Grade.EXACT: 1.0,
    Grade.INFERRED_STRONG: 0.9,
    Grade.INFERRED_WEAK: 0.5,
}


def period_start(moment: datetime | date) -> date:
    """The month a moment belongs to, as its first day. Periods are months."""
    value = moment.date() if isinstance(moment, datetime) else moment
    return value.replace(day=1)


class _AppendOnly(models.Model):
    """Rows that may be inserted and read, never updated or deleted."""

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise Immutable(f"{type(self).__name__} is append-only; create a new row")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise Immutable(f"{type(self).__name__} is append-only; it cannot be deleted")


class AttributionRuleSet(_AppendOnly):
    """One version of one tenant's ordered rule list.

    Immutable: editing produces version n+1 and the old version stays, because
    every attributed row records the version that produced it and a re-run of a
    past period must be able to reproduce the number that was reported.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="rulesets")
    version = models.PositiveIntegerField()

    # The instant from which this version is the one in force. Re-attributing a
    # past period picks the version effective then, not the newest one.
    effective_from = models.DateTimeField(default=timezone.now)

    # Vantage's model: the admin chooses how far back a new version reapplies.
    # Defaults to the period `effective_from` falls in -- current period only.
    backfill_from = models.DateField()

    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "version"], name="attribution_ruleset_unique_version"
            )
        ]
        indexes = [models.Index(fields=["tenant", "effective_from"])]
        ordering = ["-version"]

    def __str__(self) -> str:
        return f"{self.tenant_id}/v{self.version}"

    def ordered_rules(self) -> list[AttributionRule]:
        return list(self.rules.order_by("position"))

    @classmethod
    def effective(cls, tenant: Tenant, at: datetime | None = None) -> AttributionRuleSet:
        """The version in force at `at`, seeding the default ladder if none is.

        Latest `effective_from` wins; version number only breaks a tie between
        two versions effective from the same instant. A version's number is its
        creation order, and an admin may back-date a correction, so the two
        orders are independent -- ordering by version alone lets a back-dated
        v3 outrank a v2 that was genuinely in force later.
        """
        at = at or timezone.now()
        found = (
            cls.objects.filter(tenant=tenant, effective_from__lte=at)
            .order_by("-effective_from", "-version")
            .first()
        )
        if found is not None:
            return found

        from attribution.defaults import ensure_default_ruleset

        # Seeded effective from the tenant's creation, so a tenant seeded today
        # still attributes telemetry that arrived before the seed ran.
        return ensure_default_ruleset(tenant)

    def derive(
        self,
        rules: list[dict],
        *,
        effective_from: datetime | None = None,
        backfill_from: date | None = None,
        note: str = "",
        created_by=None,
    ) -> AttributionRuleSet:
        """Create the next version. This set is left exactly as it is."""
        return build_ruleset(
            self.tenant,
            rules,
            effective_from=effective_from,
            backfill_from=backfill_from,
            note=note,
            created_by=created_by,
        )

    def reapply_range(self, today: date | None = None) -> tuple[date, date]:
        """The day range this version may be reapplied over.

        Clamped to after the last closed period: a closed period is immutable, so
        a new rule version cannot rewrite it -- it can only be restated.
        """
        today = today or timezone.now().date()
        start = self.backfill_from
        last_closed = (
            ClosedPeriod.objects.filter(tenant_id=self.tenant_id).order_by("-period").first()
        )
        if last_closed is not None:
            first_open = _next_period(last_closed.period)
            start = max(start, first_open)
        return start, max(start, today)


class AttributionRule(_AppendOnly):
    """One rung. Ordered, first match wins, and it declares its own grade."""

    class Observation(models.TextChoices):
        # Which stream of recorded facts this rule draws candidates from. Adding
        # a stream is code (it needs a query); adding a rule is data.
        COMMIT = "commit", "Commits observed during a session"
        INTERVAL = "interval", "Session timeline intervals"
        FILE_TOUCH = "file_touch", "Files a session edited"
        NONE = "none", "No observation (terminal fallback)"

    class WindowMode(models.TextChoices):
        # Attribute the whole session: if it produced a commit that landed in
        # this PR, the exploration before the commit belongs to the PR too.
        SESSION = "session", "Whole session"
        # Attribute only the observation's own slice, clamped to the PR window.
        OBSERVATION = "observation", "Observation slice"

    ruleset = models.ForeignKey(AttributionRuleSet, on_delete=models.CASCADE, related_name="rules")
    position = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=100)

    observation = models.CharField(max_length=20, choices=Observation.choices)
    conditions = models.JSONField(default=dict, blank=True)

    # Confidence becomes a property of configuration rather than of Python.
    grade = models.CharField(max_length=20, choices=Grade.choices)
    # The label written onto the resolved link, and read back by the ClickHouse
    # attribution view. Data, so a tenant can add a rung without a schema change.
    method = models.CharField(max_length=20, blank=True)

    window_mode = models.CharField(
        max_length=20, choices=WindowMode.choices, default=WindowMode.SESSION
    )
    lookback_seconds = models.PositiveIntegerField(default=int(DEFAULT_LOOKBACK.total_seconds()))
    grace_seconds = models.PositiveIntegerField(default=int(DEFAULT_GRACE.total_seconds()))

    # The last rule is always the `__unallocated__` fallback and cannot be
    # deleted; without it a rule list has no defined answer for "nothing matched".
    is_terminal = models.BooleanField(default=False)
    bucket = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["ruleset", "position"], name="attribution_rule_unique_position"
            )
        ]
        ordering = ["position"]

    def __str__(self) -> str:
        return f"{self.position}:{self.name}"

    def clean(self) -> None:
        validate(self.conditions)
        if self.is_terminal and self.bucket != UNALLOCATED:
            raise RuleError(f"the terminal rule's bucket is always {UNALLOCATED}")

    def delete(self, *args, **kwargs):
        if self.is_terminal:
            raise Immutable("the terminal __unallocated__ rule cannot be deleted")
        return super().delete(*args, **kwargs)

    @property
    def confidence(self) -> float:
        return GRADE_CONFIDENCE[Grade(self.grade)]

    @property
    def lookback(self) -> timedelta:
        return timedelta(seconds=self.lookback_seconds)

    @property
    def grace(self) -> timedelta:
        return timedelta(seconds=self.grace_seconds)


def build_ruleset(
    tenant: Tenant,
    rules: list[dict],
    *,
    effective_from: datetime | None = None,
    backfill_from: date | None = None,
    note: str = "",
    created_by=None,
) -> AttributionRuleSet:
    """Persist a new version of a tenant's rules.

    The caller supplies the non-terminal rules; the `__unallocated__` fallback is
    appended here so it cannot be omitted.
    """
    effective_from = effective_from or timezone.now()
    latest = AttributionRuleSet.objects.filter(tenant=tenant).order_by("-version").first()

    ruleset = AttributionRuleSet.objects.create(
        tenant=tenant,
        version=(latest.version + 1) if latest else 1,
        effective_from=effective_from,
        backfill_from=backfill_from or period_start(effective_from),
        note=note,
        created_by=created_by,
    )

    body = [dict(rule) for rule in rules if not rule.get("is_terminal")]
    body.append(
        {
            "name": "unallocated",
            "observation": AttributionRule.Observation.NONE,
            "conditions": {},
            "grade": Grade.INFERRED_WEAK,
            "is_terminal": True,
            "bucket": UNALLOCATED,
        }
    )

    built = []
    for position, spec in enumerate(body):
        rule = AttributionRule(ruleset=ruleset, position=position, **spec)
        rule.clean()
        built.append(rule)
    AttributionRule.objects.bulk_create(built)
    return ruleset


class AttributionRun(_AppendOnly):
    """Which ruleset version produced the links currently on one pull request.

    `SessionPRLink` rows are deleted and rebuilt on every webhook, so the version
    stamp lives here rather than on the link: one row per PR, replaced by
    version, and cheap to join.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    pull_request = models.ForeignKey(
        "vcs.PullRequest", on_delete=models.CASCADE, related_name="attribution_runs"
    )
    ruleset = models.ForeignKey(AttributionRuleSet, on_delete=models.PROTECT)
    ruleset_version = models.PositiveIntegerField()
    links_written = models.PositiveIntegerField(default=0)
    ran_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "pull_request", "-ran_at"]),
            models.Index(fields=["tenant", "ran_at"]),
        ]


class ClosedPeriod(_AppendOnly):
    """A month whose attributed facts have been snapshotted and frozen.

    After this exists the period's numbers cannot change: re-attribution stops at
    its boundary and a correction is appended as a Restatement pair.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="closed_periods")
    period = models.DateField()

    ruleset = models.ForeignKey(AttributionRuleSet, on_delete=models.PROTECT)
    ruleset_version = models.PositiveIntegerField()

    # sha256 over the snapshotted rows in a fixed order. Proves the ClickHouse
    # snapshot has not drifted from what was signed off.
    fact_digest = models.CharField(max_length=64)
    row_count = models.PositiveIntegerField(default=0)
    cost_usd_derived_micros = models.BigIntegerField(default=0)

    closed_at = models.DateTimeField(default=timezone.now)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "period"], name="attribution_closedperiod_unique"
            )
        ]
        ordering = ["-period"]

    def __str__(self) -> str:
        return f"{self.tenant_id}/{self.period:%Y-%m}"


class Restatement(_AppendOnly):
    """One leg of a correction to a closed period.

    FOCUS's Ledger style: never a replacement and never a delta patched over the
    original, but a reversal of the old amount and a re-entry of the new one, so
    the audit trail shows what was reported and what replaced it.
    """

    class Kind(models.TextChoices):
        REVERSAL = "reversal", "Reversal"
        REENTRY = "reentry", "Re-entry"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    closed_period = models.ForeignKey(
        ClosedPeriod, on_delete=models.PROTECT, related_name="restatements"
    )
    # Monotonic within a period. Two legs of one correction share a batch id.
    seq = models.PositiveIntegerField()
    batch = models.UUIDField()
    kind = models.CharField(max_length=10, choices=Kind.choices)

    # Empty means directly allocated, which is the grain the snapshot uses;
    # a reserved bin is named explicitly. A correction must land on the same
    # row it corrects or the ledger sums two rows instead of netting one.
    bucket = models.CharField(max_length=64, blank=True)
    repo_key = models.CharField(max_length=255, blank=True)
    pr_number = models.PositiveIntegerField(default=0)
    developer_id = models.CharField(max_length=64, blank=True)
    team_id = models.CharField(max_length=100, blank=True)

    # Signed: a reversal is negative. Integer micros, never a float.
    amount_micros = models.BigIntegerField()

    reason = models.TextField()
    ruleset_version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["closed_period", "seq"], name="attribution_restatement_unique_seq"
            )
        ]
        ordering = ["closed_period", "seq"]


def _next_period(period: date) -> date:
    return (period.replace(day=28) + timedelta(days=7)).replace(day=1)
