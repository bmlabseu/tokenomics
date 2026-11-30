"""Which repositories a tenant's pipeline is allowed to record context for.

The two ingest streams disclose very different things, and that asymmetry is
what makes this cheap to do at all.

`fact_api_request` has no `repo_key`. Cost, tokens and model come in over OTLP
carrying a session id and nothing else; the repository is attached at *query*
time by the ASOF join to `session_interval`. So the OTLP stream cannot say what
anyone was working on, and does not need filtering.

Everything that does say it -- repo key, branch, head SHA, file paths, line
ranges, commit SHAs -- arrives on the hook stream, which is code we own running
on the developer's machine before anything is sent. That makes this the only
boundary that has to exist, and it sits there.

Three categories, because they are three different disclosures:

  organisation  A remote the tenant demonstrably owns. Recorded.
  local         No remote at all, keyed `rootcommit:<sha>`. Could as easily be
                a side project as a company repo not pushed yet, and nothing in
                the key tells them apart.
  unknown       A remote nobody connected -- `github.com/someone/thing`. Names
                a repository outright, which is the worse of the two.

An organisation opts into the last two, per category, and the default is off.
Refusing them costs no money: with no `session_interval` row for that stretch
of the session the ASOF join finds `__unscoped__` instead of a repository, the
spend bins there, and sum of parts still equals the invoice.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase

from django.core.cache import cache

from attribution import buckets

# A repository with no remote. `ingest.views.RecordSerializer.repo_key` mints
# these; `Scope.repo_visible` hides them from anyone below admin.
LOCAL_PREFIX = "rootcommit:"

# Re-exported, not redefined: the reserved allocation vocabulary has one home
# (attribution.buckets) and a second spelling of a bucket key is the kind of
# thing that agrees for a year and then does not.
#
# It must also stay byte-identical to UNSCOPED in agent/hooks/cc_context.py,
# which cannot import from here -- the hook is stdlib-only and standalone.
# test_repo_scoping reads the constant out of the hook source and asserts the
# two agree, the same guard normalize_repo_key has.
UNSCOPED = buckets.UNSCOPED

# Long enough that a busy tenant's ingest does not re-derive this per record,
# short enough that an admin toggling the setting sees it take effect while
# still on the page. Laptops add their own staleness on top -- see
# `client_policy`.
SCOPE_CACHE_TTL = 60


@dataclass(frozen=True)
class RepoScope:
    """One tenant's answer to "is this repository ours?"."""

    allow_local: bool
    allow_unknown: bool
    # `host/owner`, lower-cased, derived from repositories a webhook reported.
    owners: frozenset[str]
    # Admin-authored globs against the whole key: `github.com/acme/*`.
    patterns: tuple[str, ...]

    @property
    def enforcing(self) -> bool:
        """Whether we know enough to call a *remote* repository foreign.

        Before a VCS app is installed and before an admin writes a rule, every
        remote in the world is equally unknown, and filtering on that would
        empty the product on the customer's first day rather than protect
        anyone. So the unknown-remote rule switches on only once there is
        something to compare against.

        The local rule needs no such guard: `rootcommit:` is decidable from the
        key alone, with no knowledge of the organisation at all.
        """
        return bool(self.owners or self.patterns)

    def allows(self, repo_key: str) -> bool:
        if not repo_key or repo_key == UNSCOPED:
            # Nothing to disclose either way. Refusing here would drop the very
            # marker that keeps the timeline honest.
            return True
        if repo_key.startswith(LOCAL_PREFIX):
            return self.allow_local
        if self.allow_unknown or not self.enforcing:
            return True
        return self._owned(repo_key) or self._matched(repo_key)

    def _owned(self, repo_key: str) -> bool:
        # `github.com/acme/app` -> `github.com/acme`. A GitLab subgroup key
        # (`gitlab.com/acme/team/app`) reduces to the top-level group, which is
        # the level an organisation actually owns.
        parts = repo_key.split("/")
        return len(parts) >= 2 and "/".join(parts[:2]) in self.owners

    def _matched(self, repo_key: str) -> bool:
        # fnmatchcase, not fnmatch: fnmatch normalises case per platform, so the
        # same rule would match differently on macOS and Linux. Both sides are
        # already lower-cased by normalize_repo_key.
        return any(fnmatchcase(repo_key, pattern) for pattern in self.patterns)


def scope_for(tenant_id: int | str) -> RepoScope:
    """The tenant's scope, cached briefly. Safe to call per ingest record."""
    key = f"reposcope:{tenant_id}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    scope = _build(tenant_id)
    cache.set(key, scope, SCOPE_CACHE_TTL)
    return scope


def _build(tenant_id: int | str) -> RepoScope:
    from tenants.models import DataPolicy
    from vcs.models import Repository

    policy = DataPolicy.objects.filter(tenant_id=tenant_id).first()
    # A tenant without a policy is a bug a signal exists to prevent, but ingest
    # is not the place to raise it: collect as before and let the analytics
    # surface be the one that fails loudly.
    if policy is None:
        return RepoScope(True, True, frozenset(), ())

    owners = set()
    for repo_key in Repository.objects.filter(tenant_id=tenant_id).values_list(
        "repo_key", flat=True
    ):
        parts = (repo_key or "").split("/")
        if len(parts) >= 2:
            owners.add("/".join(parts[:2]).lower())

    patterns = tuple(
        pattern.strip().lower() for pattern in (policy.repo_allow or []) if pattern.strip()
    )

    return RepoScope(
        allow_local=policy.collect_local_repos,
        allow_unknown=policy.collect_unknown_repos,
        owners=frozenset(owners),
        patterns=patterns,
    )


def invalidate(tenant_id: int | str) -> None:
    """Drop the cached scope. Called when the policy or the repo set changes."""
    cache.delete(f"reposcope:{tenant_id}")


def client_policy(tenant_id: int | str) -> dict:
    """What the hook needs to make the same decision on the laptop.

    Rides the ingest response rather than a fetch endpoint of its own. The hook
    already POSTs here; a second request per machine per hour to learn a policy
    that changes twice a year is a request nobody has to pay for.

    Owners, never repository names. `github.com/acme` is something the
    developer holding this key already knows; the list of what the
    organisation has under it is not, and does not need to leave the server for
    the client to classify correctly.
    """
    scope = scope_for(tenant_id)
    return {
        "collect_local_repos": scope.allow_local,
        "collect_unknown_repos": scope.allow_unknown,
        "repo_owners": sorted(scope.owners),
        "repo_allow": list(scope.patterns),
        "enforcing": scope.enforcing,
    }
