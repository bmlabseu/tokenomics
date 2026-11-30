"""Linking agent sessions to pull requests.

The ladder -- commit SHA (exact), branch + time window (the workhorse), file
overlap (weak) -- is no longer written here. It is a per-tenant
`AttributionRuleSet`: an ordered list, first match wins, each rule declaring the
confidence grade it emits. What stays here are the queries that produce the
observations, because that is where the indexes are.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from attribution.engine import OBSERVERS, Observation, facts, run
from attribution.models import (
    AttributionRule,
    AttributionRuleSet,
    AttributionRun,
)
from ingest.models import Session, SessionCommit, SessionFileTouch, SessionInterval
from vcs.models import PullRequest, SessionPRLink, SessionPRLinkRetraction

# The scheme is removed before matching rather than made optional inside the
# pattern. As one optional group it could be skipped on backtracking, so
# "https://github.com/" matched with host="https" and path="//github.com" and
# produced the plausible-looking key "https/github.com" for a URL naming no
# repository at all. Stripping it first makes that unrepresentable.
_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)
_REMOTE = re.compile(
    r"^(?:[^/@]+@)?(?P<host>[^/:]+)(?::\d+)?[:/](?P<path>.+?)(?:\.git)?/?$",
    re.I,
)


def normalize_repo_key(url: str) -> str | None:
    """Reduce a remote URL to `host/owner/name`.

    Must stay behaviourally identical to `normalize_remote` in the hook. The two
    sides never talk to each other; if they disagree by so much as a trailing
    slash, sessions silently fail to join to repositories and the product looks
    broken with no error anywhere.
    """
    url = url.strip()
    match = _REMOTE.match(_SCHEME.sub("", url))
    if not match:
        return None
    host = match.group("host").lower()
    # Case-folded whole, not just the host.
    #
    # GitHub and GitLab both treat repository paths case-insensitively, and the
    # two sources we join disagree about casing: `gh repo clone acme/billing`
    # writes the remote as typed, while a webhook reports the canonical
    # `Acme/Billing`. Folding only the host left those as two different keys for
    # one repository, so the session never joined and nothing errored.
    #
    # The cost is a self-hosted server with genuinely case-distinct paths, where
    # two repositories would collapse into one key. No such host is supported,
    # and a join that silently never happens is the worse failure.
    path = match.group("path").strip("/").lower()
    if not host or not path:
        return None
    return f"{host}/{path}"


@dataclass(frozen=True)
class Candidate:
    session: Session
    method: str
    window_start: object
    window_end: object


@dataclass(frozen=True)
class Context:
    """What the observers need. The diff is not on the model, so it travels here."""

    pr: PullRequest
    changed_paths: tuple[str, ...] = ()


def _rule_window(pr: PullRequest, lookback: timedelta, grace: timedelta):
    start = pr.opened_at - lookback
    end = (pr.merged_at or pr.closed_at or timezone.now()) + grace
    return start, end


def _window_for(pr: PullRequest, rule: AttributionRule):
    return _rule_window(pr, rule.lookback, rule.grace)


def _session_bounds(session: Session):
    return session.started_at, session.ended_at or session.last_seen_at


def branch_aliases(branch: str) -> list[str]:
    """Raw spellings that normalise to the same branch.

    The hook may record a fully qualified ref. Widening the query this way keeps
    the index usable while the rule's `normalize` transform does the deciding.
    """
    if not branch:
        return [branch]
    bare = branch.removeprefix("refs/heads/").removeprefix("origin/")
    return list(
        dict.fromkeys(
            [branch, bare, f"refs/heads/{bare}", f"origin/{bare}", f"refs/remotes/origin/{bare}"]
        )
    )


# ---------------------------------------------------------------------------
# Observation providers
# ---------------------------------------------------------------------------
# Each is pre-narrowed to the target in SQL. That is an index choice, not the
# semantics: the rule's conditions still decide, and they can only narrow
# further.


@OBSERVERS.register(AttributionRule.Observation.COMMIT)
def observe_commits(context: Context, rule: AttributionRule):
    pr = context.pr
    if not pr.commit_shas:
        return
    start, end = _window_for(pr, rule)

    hits = (
        SessionCommit.objects.filter(
            tenant=pr.tenant,
            sha__in=pr.commit_shas,
            observed_at__range=(start, end),
        )
        .select_related("session")
        # DISTINCT ON requires the leading ORDER BY columns to match, or
        # PostgreSQL raises. Without it Django also picks a non-deterministic row
        # per session, and adding Meta.ordering to SessionCommit later would turn
        # that into a hard error at an unrelated call site.
        .order_by("session_id", "observed_at")
        .distinct("session_id")
    )
    for hit in hits:
        session_start, session_end = _session_bounds(hit.session)
        yield Observation(
            key=hit.session_id,
            subject=hit.session,
            values=facts(
                commit_sha=hit.sha,
                repo_key=hit.repo_key,
                session_id=hit.session.session_id,
                actor=str(hit.session.developer_id or ""),
                in_window="true" if start <= hit.observed_at <= end else "false",
            ),
            subject_start=session_start,
            subject_end=session_end,
        )


@OBSERVERS.register(AttributionRule.Observation.INTERVAL)
def observe_intervals(context: Context, rule: AttributionRule):
    """Observe the session timeline, not the session as a whole.

    A session that spends twenty minutes on `feature/x` and two hours on `main`
    must contribute twenty minutes of spend to the PR, not two hours and twenty
    minutes.
    """
    pr = context.pr
    start, end = _window_for(pr, rule)

    intervals = (
        SessionInterval.objects.filter(
            tenant=pr.tenant,
            repo_key=pr.repository.repo_key,
            branch__in=branch_aliases(pr.head_branch),
            valid_from__lte=end,
        )
        .exclude(valid_to__lt=start)
        .select_related("session")
    )

    for interval in intervals:
        # Clamp to the intersection so an interval left open by a crashed
        # session cannot bill a PR for unbounded time.
        window_start = max(interval.valid_from, start)
        window_end = min(interval.valid_to or timezone.now(), end)
        session_start, session_end = _session_bounds(interval.session)
        yield Observation(
            key=interval.session_id,
            subject=interval.session,
            values=facts(
                branch=interval.branch,
                repo_key=interval.repo_key,
                session_id=interval.session.session_id,
                actor=str(interval.session.developer_id or ""),
                in_window="true" if window_end > window_start else "false",
            ),
            window_start=window_start,
            window_end=window_end,
            subject_start=session_start,
            subject_end=session_end,
        )


@OBSERVERS.register(AttributionRule.Observation.FILE_TOUCH)
def observe_file_touches(context: Context, rule: AttributionRule):
    pr = context.pr
    changed_paths = list(context.changed_paths)
    if not changed_paths:
        return
    start, end = _window_for(pr, rule)

    touches = (
        SessionFileTouch.objects.filter(
            tenant=pr.tenant,
            repo_key=pr.repository.repo_key,
            path__in=changed_paths,
            last_touched_at__range=(start, end),
        )
        .select_related("session")
        .order_by("session_id", "last_touched_at")
        .distinct("session_id")
    )
    for touch in touches:
        session_start, session_end = _session_bounds(touch.session)
        yield Observation(
            key=touch.session_id,
            subject=touch.session,
            values=facts(
                path=touch.path,
                repo_key=touch.repo_key,
                session_id=touch.session.session_id,
                actor=str(touch.session.developer_id or ""),
                in_window="true" if start <= touch.last_touched_at <= end else "false",
            ),
            subject_start=session_start,
            subject_end=session_end,
        )


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def target_facts(pr: PullRequest, changed_paths: list[str] | None = None):
    return facts(
        commit_sha=pr.commit_shas,
        branch=pr.head_branch,
        repo_key=pr.repository.repo_key,
        path=changed_paths or [],
        actor=str(pr.author_id or ""),
    )


def _resolve(pr, changed_paths, ruleset, as_of, only=None):
    ruleset = ruleset or AttributionRuleSet.effective(pr.tenant, as_of or pr.opened_at)
    context = Context(pr=pr, changed_paths=tuple(changed_paths or ()))
    matches = run(ruleset, target_facts(pr, changed_paths), context, only=only)
    return ruleset, matches


def _candidates(pr, observation, changed_paths=None) -> list[Candidate]:
    _, matches = _resolve(pr, changed_paths, None, None, only=observation)
    return [
        Candidate(
            session=match.subject,
            method=match.rule.method,
            window_start=match.window_start,
            window_end=match.window_end,
        )
        for match in matches
    ]


def find_by_commit_sha(pr: PullRequest) -> list[Candidate]:
    return _candidates(pr, AttributionRule.Observation.COMMIT)


class UnverifiedPullRequest(Exception):
    """A pull request with no provider id was offered for attribution."""


def find_by_branch(pr: PullRequest) -> list[Candidate]:
    return _candidates(pr, AttributionRule.Observation.INTERVAL)


def find_by_file_overlap(pr: PullRequest, changed_paths: list[str]) -> list[Candidate]:
    return _candidates(pr, AttributionRule.Observation.FILE_TOUCH, changed_paths)


@transaction.atomic
def link_pull_request(
    pr: PullRequest,
    changed_paths: list[str] | None = None,
    *,
    ruleset: AttributionRuleSet | None = None,
    as_of: datetime | None = None,
) -> int:
    """Resolve and persist every session link for one PR.

    Idempotent: safe to re-run on every webhook and on a nightly sweep. Unless
    `ruleset` is given, the version used is the one that was effective when the
    PR was opened, so re-running a past period reproduces the number that was
    reported rather than the number today's rules would produce.
    """
    from attribution.periods import ensure_open

    # Refuse to place money on a pull request the provider never confirmed.
    # Attribution is the product's claim about where real spend went; making
    # that claim against a row nothing outside our database vouches for would
    # invent work, and the number would look exactly as credible as a true one.
    if not pr.is_verified:
        raise UnverifiedPullRequest(
            f"{pr.repository.repo_key}#{pr.number} has no provider id, so it "
            "cannot be confirmed to exist. Only pull requests ingested from a "
            "connected VCS installation can carry cost."
        )

    ruleset, matches = _resolve(pr, changed_paths, ruleset, as_of)

    # A closed period is signed off, so rewriting its links would drift the live
    # numbers away from the snapshot. Refuse loudly rather than skipping: the
    # caller has to decide, and a correction to a closed month is a restatement.
    # Checked against both the links already stored and the ones about to be
    # written, so neither a rewrite nor a late insertion can slip in.
    for moment in [link.window_start for link in SessionPRLink.objects.filter(pull_request=pr)] + [
        match.window_start for match in matches
    ]:
        ensure_open(pr.tenant, moment)

    # The ClickHouse mirror is insert-only: a link that disappears here (a
    # branch rename, a force-push, a rule-set change) has nothing to replace
    # it there, so record a tombstone for every session dropped from this PR
    # before the Postgres rows are deleted out from under it.
    existing = {link.session_id: link for link in SessionPRLink.objects.filter(pull_request=pr)}
    kept = {match.subject.pk for match in matches}
    SessionPRLinkRetraction.objects.bulk_create(
        [
            SessionPRLinkRetraction(tenant=pr.tenant, session_id=session_id, pull_request=pr)
            for session_id in existing
            if session_id not in kept
        ]
    )
    SessionPRLink.objects.filter(pull_request=pr).delete()
    SessionPRLink.objects.bulk_create(
        [
            SessionPRLink(
                tenant=pr.tenant,
                session=match.subject,
                pull_request=pr,
                method=match.rule.method,
                confidence=match.rule.confidence,
                window_start=match.window_start,
                window_end=match.window_end,
            )
            for match in matches
        ]
    )
    AttributionRun.objects.create(
        tenant=pr.tenant,
        pull_request=pr,
        ruleset=ruleset,
        ruleset_version=ruleset.version,
        links_written=len(matches),
    )
    return len(matches)
