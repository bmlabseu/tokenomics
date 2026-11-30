"""The git-context side-channel.

Claude Code carries `session.id` but no git; the hook carries git but no tokens.
These models are the seam that turns hook records into a joinable timeline.
"""

from __future__ import annotations

from django.db import models
from django.utils import timezone

from tenants.models import Developer, Tenant


class Session(models.Model):
    """One agent session, as seen from the hook side."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="sessions")
    # The CLI's session id. This is the join key to every OTel signal.
    session_id = models.CharField(max_length=64)

    # Which CLI produced it, matching the `tool` on the ClickHouse fact rows.
    # Defaulted rather than nullable because every session recorded before this
    # field existed came from Claude Code, and a null here would show up as an
    # "unknown agent" slice that never actually existed.
    # db_default, not just default: during a rolling deploy the previous
    # release is still inserting rows without this column, and a NOT NULL with
    # only a Django-side default makes every one of those inserts fail. The
    # ingest view answers a failed record with a 202 and a rejected count, so
    # the loss would be silent on both ends.
    tool = models.CharField(max_length=32, default="claude_code", db_default="claude_code")

    developer = models.ForeignKey(Developer, null=True, blank=True, on_delete=models.SET_NULL)

    started_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    permission_mode = models.CharField(max_length=32, blank=True)

    class Meta:
        unique_together = [("tenant", "session_id")]
        indexes = [models.Index(fields=["tenant", "started_at"])]


class SessionInterval(models.Model):
    """A contiguous period during which a session sat on one (repo, branch).

    Devs switch branches mid-session and use worktrees, so one repo+branch per
    session produces per-PR numbers that look right and are wrong. Mirrored into
    ClickHouse for the ASOF join.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="intervals")
    seq = models.PositiveSmallIntegerField()

    # Normalised `host/owner/name`, or `rootcommit:<sha>` for remoteless repos.
    repo_key = models.CharField(max_length=255, db_index=True)
    branch = models.CharField(max_length=255, blank=True)
    head_sha = models.CharField(max_length=40, blank=True)

    valid_from = models.DateTimeField()
    # Open until the next interval starts, so late records must be applied in
    # timestamp order, not arrival order.
    valid_to = models.DateTimeField(null=True, blank=True)

    # When this Postgres row was written. The ClickHouse mirror keys on it (not
    # on the interval's own timeline): an offline laptop can flush a spool days
    # after the events happened, and its intervals then carry days-old
    # `valid_from` values while being brand-new rows. Mirroring "sessions seen
    # recently" alone silently never copies those, so the ASOF join attributes
    # the stretch to whatever repository came before it. Insertion time is the
    # one stamp that is always fresh when the row is fresh.
    created_at = models.DateTimeField(default=timezone.now)

    # The mirror's high-water mark (ingest.tasks.mirror_session_intervals).
    # `created_at` alone missed a real case: a branch switch closes the
    # *previous* interval by setting its `valid_to` long after that row was
    # created, and a watermark keyed only on `created_at` would never see
    # that update once the row aged out of the lookback window -- the
    # interval would mirror as "open forever" and stay that way. `auto_now`
    # bumps on every `.save()` that includes this field, so a close (or a
    # head_sha update from the same-branch-different-commit path) is
    # indistinguishable from a fresh row to the mirror, which is exactly the
    # property the watermark needs.
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("session", "seq")]
        indexes = [models.Index(fields=["tenant", "repo_key", "branch", "valid_from"])]


class SessionCommit(models.Model):
    """A commit observed while a session was active.

    The strongest PR signal: providers list a PR's original commits even after a
    squash merge rewrites them.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="commits")
    repo_key = models.CharField(max_length=255)
    sha = models.CharField(max_length=40, db_index=True)
    observed_at = models.DateTimeField()

    # Lines this commit changed, split by whether the agent had edited the file.
    #
    # Split per file inside the commit, not per commit and not per pull request.
    # A commit made while an agent was running is not automatically the agent's
    # work -- a developer may have written most of it by hand in the same
    # session -- and calling a whole PR "AI-assisted" because one line was is
    # the claim this exists to avoid making.
    #
    # It remains a proxy: a human editing a file the agent also touched is
    # counted as assisted. It errs towards over-reporting AI, which is the safer
    # direction for a figure someone might use to argue the tool is working.
    lines_ai_assisted = models.IntegerField(default=0)
    lines_other = models.IntegerField(default=0)

    class Meta:
        unique_together = [("session", "sha")]

    @property
    def lines_total(self) -> int:
        return self.lines_ai_assisted + self.lines_other


class SessionFileTouch(models.Model):
    """Files edited during a session, relative to the repo root.

    Per (session, path), not per edit: thirty rewrites of one file carry no more
    information than a count.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="file_touches")
    repo_key = models.CharField(max_length=255)
    # Salted hash when policy sets hash_file_paths; still joins for overlap.
    path = models.CharField(max_length=1024)
    edit_count = models.PositiveIntegerField(default=1)
    last_touched_at = models.DateTimeField()

    class Meta:
        unique_together = [("session", "repo_key", "path")]


class SessionLineEdit(models.Model):
    """Line ranges an agent changed in one file, during one session.

    Line numbers, never content. `[[40, 44], [61, 61]]` says the agent changed
    lines 40-44 and 61 -- enough to attribute a commit exactly, and not enough
    to reconstruct a single character of what was written.

    Only written when the tenant's policy allows it. Absent is the default and
    the safe reading: no rows means no claim, not zero AI involvement.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="line_edits")
    repo_key = models.CharField(max_length=255)
    path = models.CharField(max_length=1024)
    # [[start, end], ...] in the working copy at the moment of the edit.
    ranges = models.JSONField(default=list)
    observed_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["tenant", "session", "repo_key"])]

    def as_lines(self) -> set[int]:
        out: set[int] = set()
        for pair in self.ranges:
            if isinstance(pair, list) and len(pair) == 2:
                out.update(range(int(pair[0]), int(pair[1]) + 1))
        return out
