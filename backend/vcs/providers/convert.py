"""The convert stage, shared by every provider.

Extraction is where providers genuinely differ -- GitLab calls the number
`iid`, Bitbucket nests the branch two levels down, GitHub puts line counts on
the object and GitLab does not. By the time a `PullRequestRecord` exists, all of
that is gone and what remains is identical work: resolve the author through the
identity ladder, and upsert one row keyed on (repository, number).

So it lives here once. A second copy per provider is the shape of bug that
gets fixed in one of them: the `if author is not None` guard below exists
because assigning `author=None` would blank an author an earlier, better-
informed pass had already resolved, and that is not a subtlety anyone wants to
rediscover three times.

`provider` is threaded through rather than inferred because it is the `source`
on every identity account, and an account attributed to the wrong source pairs
against the wrong logins.
"""

from __future__ import annotations

from identity import api as identity
from identity.models import Account
from identity.models import Method as IdentityMethod
from vcs.providers.base import PullRequestRecord


def pull_request(repository, record: PullRequestRecord, *, provider: str):
    from vcs.models import PullRequest

    tenant = repository.tenant
    author = None
    if record.author_login:
        account = identity.ensure_account(
            tenant,
            kind=Account.Kind.VCS_LOGIN,
            value=record.author_login,
            source=provider,
            connection_id=repository.installation_id or 0,
        )
        identity.resolve(account)
        author = identity.developer_for(
            identity.user_for_login(tenant, record.author_login, source=provider)
        )

    defaults = {
        "tenant": tenant,
        "title": record.title,
        "head_branch": record.head_branch,
        "base_branch": record.base_branch,
        "state": record.state,
        "opened_at": record.opened_at,
        "merged_at": record.merged_at,
        "closed_at": record.closed_at,
        "additions": record.additions,
        "deletions": record.deletions,
        "changed_files": record.changed_files,
        "has_ai_marker": record.has_ai_marker,
        "external_id": record.external_id,
    }
    # Only when we resolved one. Writing None would blank an author a better-
    # informed earlier pass had already placed -- a webhook payload carries less
    # than a backfill, and arrives later.
    if author is not None:
        defaults["author"] = author
    if record.commit_shas:
        defaults["commit_shas"] = list(record.commit_shas)

    # Keyed on (repository, number): the same PR from a webhook and from a
    # backfill updates one row instead of creating a second.
    row, _ = PullRequest.objects.update_or_create(
        repository=repository, number=record.number, defaults=defaults
    )
    return row


def commit_pairs(tenant, pairs, *, provider: str, connection_id: int = 0) -> int:
    return identity.record_pairs(
        tenant,
        pairs,
        method=IdentityMethod.VCS_COMMIT_PAIR,
        source=provider,
        connection_id=connection_id,
    )
