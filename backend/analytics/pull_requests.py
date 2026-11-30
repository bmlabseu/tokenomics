"""The pull request list: every PR in a connected repository, priced where we can.

Driven from Postgres rather than from `agg_pr_daily`, because the rollup only
contains pull requests that already had cost attributed to them. A list built
from it can never show a PR that no agent touched, and "no AI was used on this
one" is one of the more useful things the page can say -- it is the denominator
for every adoption question a manager actually asks.

Cost therefore arrives as a left join: present when we could place it, absent
otherwise, and never silently zero. A PR with no cost row is not a PR that cost
nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from django.db.models import Q

from analytics import queries
from analytics.queries import Metric, Scope, Window
from vcs.models import PullRequest

PAGE_SIZE = 100


@dataclass(frozen=True, slots=True)
class AiSignal:
    """Why we believe an agent was involved.

    A list rather than a boolean because the signals are independent and more
    are coming: an attributed session is our own measurement, the commit marker
    is the customer's VCS corroborating it, and neither implies the other. A PR
    can carry the marker while its session never reported, which is exactly the
    machine-not-instrumented case worth seeing.
    """

    key: str
    label: str


COST_SIGNAL = AiSignal("attributed_cost", "Agent cost attributed to this PR")
MARKER_SIGNAL = AiSignal("commit_marker", "Commits or description carry the agent marker")


def _window_filter(start: date, end: date) -> Q:
    """Pull requests that were alive at any point in the window.

    Not `opened_at BETWEEN`: a PR opened in March and merged in August is part
    of August's work, and a list that drops it makes the month look emptier than
    it was.
    """
    return Q(opened_at__date__lte=end) & (
        Q(merged_at__isnull=True, closed_at__isnull=True)
        | Q(merged_at__date__gte=start)
        | Q(closed_at__date__gte=start)
    )


def list_rows(
    window: Window,
    scope: Scope,
    *,
    repo_key: str = "",
    offset: int = 0,
    limit: int = PAGE_SIZE,
) -> dict:
    prs = (
        PullRequest.objects.filter(tenant_id=window.tenant_id)
        # Only pull requests the provider told us about. A number and a repo key
        # are two strings anyone can write, so without this gate a row from a
        # seed script or a bad import is listed as real work and linked to a
        # 404. Verified-only is the difference between reporting the customer's
        # repository and reporting our own database.
        .exclude(external_id="")
        .filter(_window_filter(window.start, window.end))
        .select_related("repository", "author")
    )
    if repo_key:
        prs = prs.filter(repository__repo_key=repo_key)

    total = prs.count()
    # Newest first: an unpriced list has no cost to sort by, and recency is what
    # a reviewer is looking for anyway.
    page = list(prs.order_by("-opened_at", "-number")[offset : offset + limit])

    costs = queries.pr_cost_for_keys(
        window,
        repo_keys=sorted({pr.repository.repo_key for pr in page}),
        pr_numbers=sorted({pr.number for pr in page}),
        min_group=scope.min_group,
    )

    return {
        "results": [_row(pr, costs.get((pr.repository.repo_key, pr.number)), scope) for pr in page],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


def _row(pr: PullRequest, cost: dict | None, scope: Scope) -> dict:
    signals = []
    if cost and cost.get("cost_usd_micros"):
        signals.append(COST_SIGNAL)
    if pr.has_ai_marker:
        signals.append(MARKER_SIGNAL)

    return {
        "pr_number": pr.number,
        "repo_key": pr.repository.repo_key,
        "title": pr.title,
        "branch": pr.head_branch,
        "state": pr.state,
        "opened_at": pr.opened_at,
        "merged_at": pr.merged_at,
        "additions": pr.additions,
        "deletions": pr.deletions,
        "changed_files": pr.changed_files,
        "ai": {
            "used": bool(signals),
            "signals": [s.key for s in signals],
            "labels": [s.label for s in signals],
        },
        **_cost_fields(cost, scope),
    }


def _cost_fields(cost: dict | None, scope: Scope) -> dict:
    """Cost, suppressed independently of the row it hangs off.

    The pull request itself is not the sensitive part -- it is already visible to
    anyone with the repository. The spend on it is, so the privacy floor
    suppresses the figures and leaves the PR listed. Dropping the whole row
    instead would make the list disagree with the customer's own VCS.
    """
    if cost is None:
        return {
            "sessions": 0,
            "developers": 0,
            "last_activity": None,
            "cost": Metric(None, "usd_micros", estimated=True).as_dict(),
            "input_tokens": Metric(None, "tokens").as_dict(),
            "output_tokens": Metric(None, "tokens").as_dict(),
        }

    # `shown` is decided by ClickHouse, which zeroes the figures before they
    # leave the server. Re-deciding it here would mean the real values had
    # already crossed the boundary, which is the thing invariant 8 forbids.
    if not cost["shown"]:
        return {
            "sessions": 0,
            "developers": 0,
            "last_activity": cost.get("last_activity"),
            "cost": Metric(None, "usd_micros", estimated=True, suppressed=True).as_dict(),
            "input_tokens": Metric(None, "tokens", suppressed=True).as_dict(),
            "output_tokens": Metric(None, "tokens", suppressed=True).as_dict(),
        }

    return {
        "sessions": cost["sessions"],
        "developers": cost["developers"],
        "last_activity": cost.get("last_activity"),
        "cost": Metric(
            value=cost["cost_usd_micros"],
            unit="usd_micros",
            attribution={
                "exact": cost["cost_exact_micros"],
                "inferred_strong": cost["cost_inferred_strong_micros"],
                "inferred_weak": cost["cost_inferred_weak_micros"],
                "unattributed": 0,  # by construction: these rows have a PR
            },
            estimated=True,
        ).as_dict(),
        "input_tokens": Metric(cost["input_tokens"], "tokens").as_dict(),
        "output_tokens": Metric(cost["output_tokens"], "tokens").as_dict(),
    }
