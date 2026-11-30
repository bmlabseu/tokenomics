"""Repositories and pull requests, populated from VCS webhooks."""

from __future__ import annotations

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models

from ingest.models import Session
from tenants.models import Developer, Tenant


class Installation(models.Model):
    """A GitHub App / GitLab / Bitbucket installation on the tenant's org."""

    class Provider(models.TextChoices):
        GITHUB = "github", "GitHub"
        GITLAB = "gitlab", "GitLab"
        BITBUCKET = "bitbucket", "Bitbucket"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="vcs_installations")
    provider = models.CharField(max_length=20, choices=Provider.choices)
    external_id = models.CharField(max_length=100)
    # App installation tokens are short-lived; this holds the refresh material.
    credentials_encrypted = models.BinaryField()
    webhook_secret_encrypted = models.BinaryField()

    # Human-facing label ("acme" org login, GitLab group path, Bitbucket
    # workspace) so an admin can tell two installations apart without decoding
    # an external id.
    display_name = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    # Last successful provider call; NULL until the first discovery runs. The
    # UI reads this to say "connected, never synced" vs "connected".
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        unique_together = [("tenant", "provider", "external_id")]


class Repository(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="repositories")
    installation = models.ForeignKey(Installation, null=True, blank=True, on_delete=models.SET_NULL)

    # `host/owner/name`, produced by the same normalisation the hook applies to
    # `git remote get-url`. Both sides must agree exactly or nothing joins, so
    # the normaliser is shared code, not two implementations.
    repo_key = models.CharField(max_length=255)
    default_branch = models.CharField(max_length=255, default="main")

    class Meta:
        unique_together = [("tenant", "repo_key")]


class PullRequest(models.Model):
    class State(models.TextChoices):
        OPEN = "open", "Open"
        MERGED = "merged", "Merged"
        CLOSED = "closed", "Closed"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    repository = models.ForeignKey(
        Repository, on_delete=models.CASCADE, related_name="pull_requests"
    )
    number = models.PositiveIntegerField()
    title = models.TextField(blank=True)

    # The provider's own id for this pull request, and the only evidence that it
    # exists outside our database.
    #
    # Nothing else here proves provenance: a number and a repo key are two
    # strings anyone can write, so without this a row invented by a seed script,
    # an import or a bug is indistinguishable from a real pull request. We would
    # then place real money on a pull request that does not exist and link a
    # reviewer to a 404. Only the provider populates it, so `is_verified` is the
    # gate for both display and attribution.
    external_id = models.CharField(max_length=100, blank=True)

    author = models.ForeignKey(Developer, null=True, blank=True, on_delete=models.SET_NULL)
    head_branch = models.CharField(max_length=255, db_index=True)
    base_branch = models.CharField(max_length=255)

    state = models.CharField(max_length=10, choices=State.choices)
    opened_at = models.DateTimeField()
    merged_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    additions = models.IntegerField(default=0)
    deletions = models.IntegerField(default=0)
    changed_files = models.IntegerField(default=0)

    # Every commit the provider lists on the PR, including ones a squash merge
    # later discards. Kept denormalised because it is the exact-match key and
    # joining through a commit table adds nothing.
    commit_shas = ArrayField(models.CharField(max_length=40), default=list, blank=True)

    # True when the PR body or its commits carry the marker configured via the
    # `attribution` setting. An independent signal: it confirms Claude Code was
    # involved without depending on our own session data.
    has_ai_marker = models.BooleanField(default=False)

    first_review_at = models.DateTimeField(null=True, blank=True)
    review_count = models.IntegerField(default=0)

    class Meta:
        unique_together = [("repository", "number")]
        indexes = [
            models.Index(fields=["tenant", "opened_at"]),
            models.Index(fields=["tenant", "state", "merged_at"]),
        ]

    @property
    def is_verified(self) -> bool:
        """Whether the provider told us this pull request exists."""
        return bool(self.external_id)


class SessionPRLink(models.Model):
    """The resolved link between agent work and a pull request.

    Deliberately not a ForeignKey on Session: one session can contribute to
    several PRs, and one PR is almost always the product of many sessions.
    """

    class Method(models.TextChoices):
        # A commit recorded during the session appears in the PR. Unambiguous.
        COMMIT_SHA = "commit_sha", "Commit SHA"
        # The session was on the PR's head branch while the PR was open.
        BRANCH = "branch", "Branch and time window"
        # Files the session edited overlap the PR's changed files, within the
        # PR's lifetime. Last resort, for detached HEAD and unusual workflows.
        FILE_OVERLAP = "file_overlap", "File overlap"

    CONFIDENCE = {
        Method.COMMIT_SHA: 1.0,
        Method.BRANCH: 0.9,
        Method.FILE_OVERLAP: 0.5,
    }

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="pr_links")
    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="session_links"
    )

    method = models.CharField(max_length=20, choices=Method.choices)
    confidence = models.FloatField()

    # The slice of the session attributed to this PR. Cost is summed over this
    # window in ClickHouse rather than over the whole session, so a session that
    # touched three branches does not bill all three for its full spend.
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("session", "pull_request", "window_start")]
        indexes = [models.Index(fields=["tenant", "pull_request"])]


class SessionPRLinkRetraction(models.Model):
    """A (session, PR) link that link_pull_request removed.

    The ClickHouse mirror is insert-only, so a deleted link needs a row to
    say so. Append-only: the mirror reads rows newer than its lookback and
    writes a tombstone for each; nothing updates them.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    session = models.ForeignKey(Session, on_delete=models.CASCADE)
    pull_request = models.ForeignKey(PullRequest, on_delete=models.CASCADE)
    retracted_at = models.DateTimeField(auto_now_add=True, db_index=True)
