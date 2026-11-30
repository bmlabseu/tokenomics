"""Weekly digest content.

Renders the same policy-scoped summaries `OverviewView` reads -- reusing
`analytics.queries` directly rather than a second, ad hoc query -- so a
digest can never show a recipient more than the API they could already call
would show them. In particular: a TEAM_ONLY tenant's `Scope.individuals_allowed`
is False regardless of role, so `developer_summary` returns nothing and no
per-developer figure ever reaches an email (CLAUDE.md invariant 8; see
`test_notifications_digest.py::test_a_team_only_tenant_gets_no_developer_names_in_the_digest`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from accounts.models import Role
from analytics.queries import Scope, Window, developer_summary, org_cost_split, team_summary

DIGEST_DAYS = 7
TOP_DEVELOPERS = 10


def digest_window(tenant, *, today: date | None = None) -> Window:
    end = today or date.today()
    start = end - timedelta(days=DIGEST_DAYS)
    return Window(tenant_id=str(tenant.pk), start=start, end=end)


def digest_scope(tenant) -> Scope:
    # OWNER is the most permissive *role* a membership can carry. What
    # actually gates per-developer figures is `policy.reporting_granularity`
    # via `Scope.individuals_allowed` -- passing OWNER here asks "what would
    # the most senior person in this tenant be shown", which is exactly the
    # ceiling the policy enforces, never a bypass of it.
    return Scope(policy=tenant.policy, role=Role.OWNER)


def _usd(micros: int) -> str:
    return f"${micros / 1_000_000:,.2f}"


@dataclass(frozen=True)
class DigestContent:
    subject: str
    body: str


def render_digest(tenant, *, today: date | None = None) -> DigestContent:
    window = digest_window(tenant, today=today)
    scope = digest_scope(tenant)

    metered, seat_covered = org_cost_split(window)
    teams = team_summary(window, scope)
    # Empty whenever the policy forbids individual reporting -- see the
    # module docstring. Not gated here a second time: `developer_summary`
    # already returns [] under TEAM_ONLY, and duplicating that check would be
    # exactly the kind of second copy of a rule that drifts from the first.
    people = developer_summary(window, scope, limit=TOP_DEVELOPERS)

    lines = [
        f"Tokenomics weekly digest for {tenant.name}",
        f"{window.start:%Y-%m-%d} to {window.end:%Y-%m-%d}",
        "",
        f"Total spend: {_usd(metered + seat_covered)}",
        f"  Metered: {_usd(metered)}",
        f"  Seat-covered (already paid for by a subscription): {_usd(seat_covered)}",
        "",
    ]

    if teams:
        lines.append("By team:")
        for row in teams:
            cost = row["cost"]["value"] or 0
            lines.append(f"  {row['team_id']}: {_usd(cost)} ({row['developers']} developers)")
        lines.append("")

    if people:
        lines.append("Top developers:")
        for row in people:
            cost = row["cost"]["value"] or 0
            lines.append(f"  {row['user_email']}: {_usd(cost)}")
        lines.append("")

    lines.append("Open the full dashboard in Tokenomics for the complete breakdown.")

    return DigestContent(
        subject=f"Tokenomics weekly digest — {tenant.name}",
        body="\n".join(lines),
    )
