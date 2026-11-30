"""ClickHouse query layer.

DRF's ORM machinery does not apply here: the facts live in ClickHouse, so there
are no models to serialise. What matters instead is that every query goes
through `TenantQuery` (which refuses unscoped SQL), and that every number comes
back wrapped in an envelope carrying its attribution and estimation state.

A bare number in a response becomes an unmarked number in the UI, and an
unmarked number is a claim we cannot back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from accounts.models import INDIVIDUAL_VISIBILITY_ROLES, Role
from analytics.guard import TenantQuery
from attribution.buckets import UNALLOCATED, UNASSIGNED, WITHHELD
from identity.models import User as IdentityUser
from tenants.models import DataPolicy
from vcs import scoping


@dataclass(frozen=True)
class Window:
    tenant_id: str
    start: date
    end: date
    tz: str = "UTC"


@dataclass
class Metric:
    """The standard shape of every numeric field in an API response.

    `estimated` and `attribution` are orthogonal. A figure can be
    exact-attribution and estimated-cost simultaneously, and the UI marks the
    two independently -- so they must travel independently.
    """

    # None is a real state and not the same as suppressed: it means nothing was
    # measured here, which the UI renders as an em dash rather than the closed
    # door it uses for a privacy floor.
    value: int | float | None
    unit: str
    attribution: dict[str, int] = field(default_factory=dict)
    estimated: bool = False
    suppressed: bool = False

    def as_dict(self) -> dict:
        return {
            "value": None if self.suppressed else self.value,
            "unit": self.unit,
            "attribution": self.attribution,
            "estimated": self.estimated,
            "suppressed": self.suppressed,
        }


def suppressed(unit: str) -> Metric:
    return Metric(value=0, unit=unit, suppressed=True)


# ---------------------------------------------------------------------------
# Suppression, enforced in SQL
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scope:
    """How much this caller is allowed to resolve.

    `DataPolicy.reporting_granularity` is a ceiling and the role is a floor: a
    TEAM_ONLY tenant yields no per-developer rows to anyone, including an owner.

    `self_developer_id` is the third axis -- a GDPR access-right carve-out so a
    member can always see their own data even under a policy that hides
    everyone else's. It is distinct from `individuals_allowed` and deliberately
    does not widen that check: `individuals_allowed` stays the ceiling that
    governs *everyone else's* rows, while `self_access_allowed` governs exactly
    one row -- the caller's own. The two are orthogonal, like estimated and
    attribution are: a figure can be self-accessible and still not make the
    role an individual-viewer.
    """

    policy: DataPolicy
    role: str
    team_id: str | None = None
    self_developer_id: str | None = None

    @property
    def individuals_allowed(self) -> bool:
        if self.policy.reporting_granularity == DataPolicy.Granularity.INDIVIDUAL:
            return self.role in INDIVIDUAL_VISIBILITY_ROLES
        return False

    @property
    def self_access_allowed(self) -> bool:
        """Whether the caller may see the row that is themselves.

        True whenever the login -> Developer edge has been resolved, whatever
        the reporting policy says. A person asking "what does this organisation
        measure about me" is entitled to an answer that is not gated behind a
        team-level floor: the floor exists to stop identifying *others* from a
        small group, and a self-row identifies nobody the caller did not bring
        with them. Requires the edge, so an unresolved login is indistinguishable
        from a developer who has no facts -- which is the honest reading, not a
        widened view.
        """
        return bool(self.self_developer_id)

    @property
    def min_group(self) -> int:
        # 1 disables the HAVING clause without branching the SQL.
        return 1 if self.individuals_allowed else max(1, self.policy.min_group_size)

    @property
    def local_repos_allowed(self) -> bool:
        """Whether this caller may see repositories with no remote.

        A `rootcommit:` repo key is someone's local checkout, not company
        work assigned by anyone -- it could as easily be a side project as an
        early-stage clone of a real repo not yet pushed. Showing it in the
        shared repositories list next to named company repos, on an org
        tenant, publishes a fact about what an employee works on outside
        whatever the org actually tracks. A solo tenant's owner is exempt in
        practice, not by a special case: they hold OWNER on their own tenant,
        so this is always true for them, and there is no "shared view" for a
        tenant of one anyway.
        """
        return self.role in (Role.OWNER, Role.ADMIN)

    @property
    def unresolved_team_lead(self) -> bool:
        """A team_lead with no team -- a broken membership, not org-wide access.

        `team_id` being unset means two different things depending on the role,
        and every query function that branches `if scope.team_id: <team query>
        else: <org-wide query>` was conflating them: for anyone else, unset
        means "not team-restricted, see everything the policy allows" -- the
        correct default. For a TEAM_LEAD it means their `Membership.team` is
        null (never assigned, or the team was deleted under them via
        `on_delete=SET_NULL`), and falling through to the org-wide branch quietly
        promotes them to an owner's view. Callers must check this before
        `team_id` and refuse rather than fall through.
        """
        return self.role == Role.TEAM_LEAD and self.team_id is None

    def repo_visible(self, repo_key: str) -> bool:
        """The one check both the list and the detail endpoint must agree on.

        The list omits a hidden local repo's row entirely, but its key is
        just a git commit hash -- guessable, and not a secret -- so the
        detail endpoint (and anything keyed off the same repo_key, such as
        the line-attribution lookups) has to refuse it independently rather
        than trust that nobody reaches it by a route other than the list.
        """
        if repo_key == scoping.UNSCOPED:
            # Not a repository at all -- a marker that a stretch of a session
            # happened outside what this organisation collects. It carries no
            # name, no branch and no paths, so there is nothing for a detail
            # page to show, and answering as though it were a repository would
            # invite exactly the reading it exists to prevent.
            return False
        return self.local_repos_allowed or not repo_key.startswith(scoping.LOCAL_PREFIX)


# Suppression lives in the HAVING clause, not in Python. If a group is too small
# to report, its rows must never cross the ClickHouse boundary into the web
# process at all -- "the frontend does not render it" is not a control anyone
# should accept, and it is not what was agreed with a works council.
DEVELOPER_SUMMARY = """
SELECT
    developer_id,
    any(user_email)                        AS user_email,
    any(team_id)                           AS team_id,
    countMerge(requests)                   AS requests,
    uniqMerge(sessions)                    AS sessions,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_subscription_micros)     AS cost_subscription_micros,
    sumMerge(cost_usd_vendor_micros)       AS cost_usd_vendor_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  -- Developers who objected to individual reporting. Dropped rather than
  -- anonymised because nothing in this response's totals is derived from these
  -- rows -- see `withheld_developer_ids`. `has` rather than `NOT IN` so an
  -- empty list matches nothing instead of behaving like an empty tuple.
  AND NOT has({withheld:Array(String)}, developer_id)
GROUP BY developer_id
ORDER BY cost_usd_micros DESC
LIMIT {limit:UInt32}
"""

# The GDPR self-access carve-out: exactly one row, the caller's own. This is
# the only query that runs under a team-only policy and still returns a
# developer row, and it can do that because it cannot return anyone else's --
# the id is bound from the login account's own Developer edge, not chosen by
# the caller, and `withheld` is deliberately absent: objecting to reporting
# hides you from others, never from yourself.
DEVELOPER_SUMMARY_SELF = """
SELECT
    developer_id,
    any(user_email)                        AS user_email,
    any(team_id)                           AS team_id,
    countMerge(requests)                   AS requests,
    uniqMerge(sessions)                    AS sessions,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_subscription_micros)     AS cost_subscription_micros,
    sumMerge(cost_usd_vendor_micros)       AS cost_usd_vendor_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND developer_id = {self_developer_id:String}
GROUP BY developer_id
LIMIT 1
"""

# A team lead's own roster, not the organisation's. Without this a team_lead
# passed the same individuals_allowed check an owner does and then received
# every developer in the tenant -- a team-scoped role with an org-scoped
# answer, which is worse than not shipping the role at all.
DEVELOPER_SUMMARY_FOR_TEAM = """
SELECT
    developer_id,
    any(user_email)                        AS user_email,
    any(team_id)                           AS team_id,
    countMerge(requests)                   AS requests,
    uniqMerge(sessions)                    AS sessions,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_subscription_micros)     AS cost_subscription_micros,
    sumMerge(cost_usd_vendor_micros)       AS cost_usd_vendor_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  -- Table-qualified: the SELECT list aliases any(team_id) back to `team_id`,
  -- and an unqualified reference here resolved to that alias instead of the
  -- raw column, which is an aggregate and therefore illegal in a WHERE clause.
  AND agg_developer_daily.team_id = {team_id:String}
  -- Developers who objected to individual reporting. Dropped rather than
  -- anonymised because nothing in this response's totals is derived from these
  -- rows -- see `withheld_developer_ids`. `has` rather than `NOT IN` so an
  -- empty list matches nothing instead of behaving like an empty tuple.
  AND NOT has({withheld:Array(String)}, developer_id)
GROUP BY developer_id
ORDER BY cost_usd_micros DESC
LIMIT {limit:UInt32}
"""

TEAM_SUMMARY = """
SELECT
    team_id,
    uniqMerge(developers)                  AS developers,
    countMerge(requests)                   AS requests,
    uniqMerge(sessions)                    AS sessions,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_subscription_micros)     AS cost_subscription_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    -- Per-token-type sharing coefficients need these -- see
    -- _cost_by_token_type. Not exposed in the response shape; read only by
    -- the sharing computation below.
    sumMerge(cache_read_tokens)            AS cache_read_tokens,
    sumMerge(cache_creation_tokens)        AS cache_creation_tokens
FROM agg_team_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
GROUP BY team_id
-- The privacy boundary. A team of two is a name and a number away from being an
-- individual report.
HAVING developers >= {min_group:UInt8}
ORDER BY cost_usd_micros DESC
"""

# A team lead sees their own team's row, not every other team's. min_group
# still applies underneath -- a team_lead over a team of one gets suppressed
# exactly as an owner would, the floor does not bend for the person it is
# floored to.
TEAM_SUMMARY_FOR_TEAM = """
SELECT
    team_id,
    uniqMerge(developers)                  AS developers,
    countMerge(requests)                   AS requests,
    uniqMerge(sessions)                    AS sessions,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_subscription_micros)     AS cost_subscription_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens,
    sumMerge(cache_creation_tokens)        AS cache_creation_tokens
FROM agg_team_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND team_id = {team_id:String}
GROUP BY team_id
HAVING developers >= {min_group:UInt8}
ORDER BY cost_usd_micros DESC
"""


# Shown beside every per-PR view. A breakdown covering 60% of spend is
# misleading unless the other 40% is visible in the same frame, and this doubles
# as the rollout-health metric customer success lives in.
COVERAGE = """
SELECT
    sumMerge(cost_exact_micros)            AS exact,
    sumMerge(cost_inferred_strong_micros)  AS inferred_strong,
    sumMerge(cost_inferred_weak_micros)    AS inferred_weak,
    sumMerge(cost_unattributed_micros)     AS unattributed,
    sumMerge(cost_usd_derived_micros)      AS total
FROM agg_coverage_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
"""

# Price-book coverage (Feature 2c): how many requests in the window landed
# with each `cost_basis`. No rollup exists for this yet (the column has no
# backfill, so a rollup would misreport every day before it shipped) --
# `fact_api_request FINAL` is deliberate, the same way analytics.tasks reads
# this table directly, to collapse a replayed batch before counting it.
COST_BASIS_COUNTS = """
SELECT
    cost_basis,
    count() AS requests
FROM v_fact_billable(tenant_id = {tenant_id:String})
WHERE tenant_id = {tenant_id:String}
  AND toDate(ts) BETWEEN {start:Date} AND {end:Date}
GROUP BY cost_basis
"""

# The models behind `cost_basis = 'unpriced'` in this tenant's own traffic --
# the join key into Postgres's `UnpricedModel`, below. Never the other
# direction (shipping `UnpricedModel` wholesale to every tenant): a model only
# some other tenant ever ran has no business appearing on this one's page.
UNPRICED_MODELS_OBSERVED = """
SELECT DISTINCT model
FROM v_fact_billable(tenant_id = {tenant_id:String})
WHERE tenant_id = {tenant_id:String}
  AND toDate(ts) BETWEEN {start:Date} AND {end:Date}
  AND cost_basis = 'unpriced'
  AND model != ''
"""

# Acceptance comes from tool_decision, not tool_result: a tool_result only
# exists if the tool ran, so deriving acceptance from it yields a structural
# 100%.
TOOL_ACCEPTANCE = """
SELECT
    tool_name,
    sumMerge(accepted) AS accepted,
    sumMerge(rejected) AS rejected
FROM agg_tool_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
GROUP BY tool_name
ORDER BY accepted + rejected DESC
"""


# Day-bucketed spend, stacked by a dimension. The daily rollup already carries
# day, model, tool and team in its sort key, so this is a prefix scan.
#
# Granularity is interpolated, never bound: ClickHouse takes a function name
# here, not a value. `_BUCKET` is the allowlist that makes that safe.
COST_OVER_TIME = """
SELECT
    {bucket}(day)                           AS bucket,
    {group_expr}                            AS series,
    -- Billed plus seat-covered, because this chart answers "what did the work
    -- consume", not "what will the invoice say". An organisation entirely on
    -- subscription seats is billed nothing, and charting only metered spend
    -- would draw them a flat zero line while they burn millions of tokens.
    -- The panel says every figure is estimated; the per-developer table is
    -- where the two are kept apart.
    sumMerge(cost_usd_derived_micros)
        + sumMerge(cost_subscription_micros)  AS cost_usd_micros,
    sumMerge(input_tokens)                  AS input_tokens,
    sumMerge(output_tokens)                 AS output_tokens,
    countMerge(requests)                    AS requests
FROM agg_developer_daily
WHERE tenant_id = {{tenant_id:String}}
  AND day BETWEEN {{start:Date}} AND {{end:Date}}
GROUP BY bucket, series
ORDER BY bucket, cost_usd_micros DESC
"""

_BUCKET = {
    "day": "toDate",
    "week": "toMonday",
    "month": "toStartOfMonth",
}

# `none` collapses to a single series rather than a special-cased query.
_GROUP_BY = {
    "model": "model",
    "tool": "tool",
    "team": "team_id",
    "none": "'total'",
}

# A stacked chart past this many series is unreadable, and the tail is noise.
MAX_SERIES = 6

# The folded tail. A reserved name, like the other buckets.
OTHER = "__other__"


# ---------------------------------------------------------------------------
# Callables
# ---------------------------------------------------------------------------


def withheld_developer_ids(tenant_id: str) -> list[str]:
    """Developers who have objected to being reported on individually.

    `Developer.excluded_from_reporting` is set when somebody exercises an
    objection or erasure right, and it has meant "retained in aggregate, never
    surfaced individually" since the first migration. Two different things
    follow from that, and which one applies depends on where the total comes
    from:

    A list that only names people -- `/developers`, a repository's contributor
    faces -- drops the row. No total in those responses is derived from it, so
    nothing moves.

    A response whose totals are summed from the same rows as the names --
    repository and pull request detail -- keeps the row and replaces the
    identity with `__withheld__`. Dropping it there would quietly reduce a
    repository's cost, which is the aggregate the right explicitly preserves.

    Not cached. It is a compliance control, and a minute of staleness on "stop
    naming me" is a minute of doing the thing somebody asked us to stop.
    """
    from tenants.models import Developer

    # `Window.tenant_id` is a string because ClickHouse stores it as one, and it
    # is the Postgres primary key only by convention -- nothing in the type says
    # so, and the ClickHouse tests use synthetic ids. A non-numeric one belongs
    # to no Postgres tenant, so it has no developers and therefore no
    # objections; without this the lookup raises ValueError from inside the
    # query guard, which is a long way from anything a reader could diagnose.
    if not str(tenant_id).isdigit():
        return []

    return [
        str(pk)
        for pk in Developer.objects.filter(
            tenant_id=tenant_id, excluded_from_reporting=True
        ).values_list("pk", flat=True)
    ]


def _individual_summary(scope: Scope, window: Window, limit: int) -> tuple[str, dict] | None:
    """The unfiltered or team-scoped individual summary, or None for no answer."""
    if scope.unresolved_team_lead:
        # A team_lead with no team is a broken membership, not an owner. Falling
        # through to the unfiltered query would answer with every developer in
        # the tenant -- the exact "team-scoped role, org-scoped answer" failure
        # the _FOR_TEAM variant exists to prevent, reached by a different door.
        return None
    params = {
        "start": window.start,
        "end": window.end,
        "limit": limit,
    }
    if scope.team_id:
        params["team_id"] = scope.team_id
        return DEVELOPER_SUMMARY_FOR_TEAM, params
    return DEVELOPER_SUMMARY, params


def developer_summary(window: Window, scope: Scope, limit: int = 200) -> list[dict]:
    if scope.individuals_allowed:
        chosen = _individual_summary(scope, window, limit)
        if chosen is None:
            return []
        sql, params = chosen
    elif scope.self_access_allowed:
        # The GDPR carve-out: one row, the caller's own, whatever the policy
        # says about everyone else.
        sql, params = (
            DEVELOPER_SUMMARY_SELF,
            {
                "start": window.start,
                "end": window.end,
                "self_developer_id": scope.self_developer_id,
            },
        )
    else:
        # Not a filtered query -- there is no per-developer answer to give under
        # this policy. Callers get team rollups instead, and the API says so
        # rather than returning an empty list that reads as "no data".
        return []

    rows = TenantQuery(window.tenant_id).run(sql, params)
    people = [
        {
            "developer_id": row["developer_id"],
            "user_email": row["user_email"],
            "team_id": row["team_id"],
            "sessions": row["sessions"],
            "requests": row["requests"],
            "cost": Metric(row["cost_usd_micros"], "usd_micros", estimated=True).as_dict(),
            # Beside `cost`, never inside it. A seat has already paid for these
            # tokens, so the two must not be added together.
            "seat_covered_cost": Metric(
                row.get("cost_subscription_micros", 0), "usd_micros", estimated=True
            ).as_dict(),
            # What the vendor says it cost, beside what we derived. Never the
            # displayed figure (invariant 5) -- it is here so the gap between the
            # two is visible. A cache write's price depends on a duration no
            # source reports, so our figure is a floor, and a floor presented
            # without its reference reads as an exact number.
            "vendor_cost": Metric(
                row.get("cost_usd_vendor_micros", 0), "usd_micros", estimated=False
            ).as_dict(),
            "input_tokens": Metric(row["input_tokens"], "tokens").as_dict(),
            "output_tokens": Metric(row["output_tokens"], "tokens").as_dict(),
            "cache_read_tokens": Metric(row["cache_read_tokens"], "tokens").as_dict(),
        }
        for row in rows
    ]
    attach_avatars(window.tenant_id, people)
    return people


def team_summary(
    window: Window,
    scope: Scope,
    *,
    share: str | None = None,
    keep: list[str] | None = None,
) -> list[dict]:
    """Spend per team.

    `share` opts into redistributing the unassigned pool: None leaves it visible
    as its own row (the default, and the honest one), "proportional" or "even"
    spread it. A spread figure is reported separately from the direct one and
    never collapses into it, so the measured number stays recoverable.
    """
    if scope.team_id and share is not None:
        # Invariant 12: coefficients are computed over the unfiltered set, then
        # the filtered-out portion is dropped -- never the other way round, or
        # a filtered view redistributes only what it can see and one team
        # silently absorbs a share that was never theirs. A team-scoped `scope`
        # restricts the SQL before any coefficient is computed, which is
        # exactly backwards for this. No caller does this today; refusing it
        # outright is cheaper than trusting the next one to remember why.
        raise ValueError("team_summary cannot combine team scoping with sharing")
    if scope.unresolved_team_lead:
        # Same reasoning as developer_summary: an unassigned team_lead must not
        # fall through to the org-wide query just because team_id is unset for
        # the same reason a normal, unrestricted caller's is.
        return []

    params = {"start": window.start, "end": window.end, "min_group": scope.min_group}
    if scope.team_id:
        params["team_id"] = scope.team_id
        sql = TEAM_SUMMARY_FOR_TEAM
    else:
        sql = TEAM_SUMMARY

    rows = TenantQuery(window.tenant_id).run(sql, params)

    if share is None and keep is None:
        return [_team_row(row) for row in rows]

    return _team_rows_with_sharing(rows, share, keep)


def _team_row(row: dict, shared_micros: int = 0, method: str | None = None) -> dict:
    direct = row["cost_usd_micros"]
    return {
        "team_id": row["team_id"] or UNASSIGNED,
        "developers": row["developers"],
        "sessions": row["sessions"],
        "requests": row["requests"],
        "cost": Metric(direct + shared_micros, "usd_micros", estimated=True).as_dict(),
        "direct_cost": Metric(direct, "usd_micros", estimated=True).as_dict(),
        "shared_cost": Metric(shared_micros, "usd_micros", estimated=True).as_dict(),
        "shared_method": method,
        # Its own column, never folded into `cost`. A seat has already paid for
        # these tokens, so adding the two gives a total that reconciles against
        # no invoice -- while hiding it makes "is this seat being used"
        # unanswerable.
        "seat_covered_cost": Metric(
            row.get("cost_subscription_micros", 0), "usd_micros", estimated=True
        ).as_dict(),
        "input_tokens": Metric(row["input_tokens"], "tokens").as_dict(),
        "output_tokens": Metric(row["output_tokens"], "tokens").as_dict(),
    }


def _cost_by_token_type(row: dict) -> dict[str, int]:
    """This team's own direct cost, split into per-token-type buckets.

    `attribution.sharing.allocate` has always taken a per-token-type cost
    weight, but until migration 0026 `agg_team_daily` stored one blended
    `cost_usd_derived_micros` per team -- no per-type cost -- so the only
    caller passed a single `{"total": cost}` bucket regardless, which is the
    DEBT-01 gap `plans/README.md` tracked.

    This is not a re-derivation of a genuine per-type cost: that would need
    per-model, per-day pricing joined against a rollup that already merges
    both away, which is a materially bigger change than wiring up a value
    that was already being computed and thrown away. `apportion` instead
    divides the team's known, correct total pro-rata by each type's *token
    count*. That split is exact where cost is linear in tokens at a single
    rate -- true for any team whose traffic sits on one model's pricing for
    the window -- and an honest approximation, not a fabricated precision,
    for a team mixing models of different prices: it separates cache reads
    from output tokens at all, which the single blended bucket it replaces
    could not do regardless of model mix. `apportion`'s largest-remainder
    split guarantees the parts still sum to the real total either way, so
    `direct_cost` is never wrong even when the per-type split is approximate.
    """
    from attribution.sharing import apportion

    counts = {
        "input": row["input_tokens"],
        "output": row["output_tokens"],
        "cache_read": row["cache_read_tokens"],
        "cache_creation": row["cache_creation_tokens"],
    }
    if sum(counts.values()) <= 0:
        # A cost with no recorded tokens at all (billing_mode oddities, a
        # metric-path anomaly) must not silently zero out under `apportion`'s
        # "no weights, nothing to split" rule -- see sharing.py's own
        # fallback in `_weights` for the same reasoning applied to a pool.
        return {"input": row["cost_usd_micros"]}
    return apportion(row["cost_usd_micros"], counts)


def _team_rows_with_sharing(
    rows: list[dict], share: str | None, keep: list[str] | None
) -> list[dict]:
    from attribution.buckets import SHARED
    from attribution.sharing import Direct, allocate

    by_team = {(row["team_id"] or UNASSIGNED): row for row in rows}
    pool = by_team.pop(UNASSIGNED, None)
    pool_micros = pool["cost_usd_micros"] if pool and share else 0

    # Coefficients come from the whole population, never the filtered subset --
    # otherwise a team's shared cost changes depending on what else is on screen.
    result = allocate(
        [Direct(team, _cost_by_token_type(row)) for team, row in by_team.items()],
        pools={SHARED: _cost_by_token_type(pool)} if pool_micros else None,
        keep=keep,
    )

    out = [
        _team_row(by_team[a.key], a.shared_micros, share if a.shared_micros else None)
        for a in result.allocations
    ]

    # Invariant 11: the pool is a row, never a null. Two ways it stays a row:
    # sharing was not requested, or it was and the engine found no basis to
    # spread it (nobody had direct spend). `unallocable_micros` is the engine's
    # word for the second case and dropping it is a silent shortfall against
    # the invoice.
    unspread = pool["cost_usd_micros"] if pool and not pool_micros else result.unallocable_micros
    if pool and unspread:
        kept = keep is None or UNASSIGNED in keep
        if kept:
            out.append(_team_row({**pool, "cost_usd_micros": unspread}))
    return out


def coverage(window: Window) -> dict:
    rows = TenantQuery(window.tenant_id).run(COVERAGE, {"start": window.start, "end": window.end})
    row = rows[0] if rows else {}
    total = row.get("total") or 0

    basis_rows = TenantQuery(window.tenant_id).run(
        COST_BASIS_COUNTS, {"start": window.start, "end": window.end}
    )
    # '' is a row written before this column existed, not a fourth confidence
    # level -- it must never be folded into "complete", which is precisely the
    # silent-zero failure mode `cost_basis` exists to end.
    basis = {r["cost_basis"]: r["requests"] for r in basis_rows}

    return {
        "exact": row.get("exact", 0),
        "inferred_strong": row.get("inferred_strong", 0),
        "inferred_weak": row.get("inferred_weak", 0),
        "unattributed": row.get("unattributed", 0),
        "total": total,
        "attributed_pct": round(100.0 * (total - row.get("unattributed", 0)) / total, 2)
        if total
        else None,
        "priced_complete": basis.get("complete", 0),
        "priced_floor": basis.get("floor", 0),
        "priced_estimated": basis.get("estimated", 0),
        "priced_unpriced": basis.get("unpriced", 0),
        "priced_unrecorded": basis.get("", 0),
        "unpriced_models": _unpriced_models_observed(window),
    }


def _unpriced_models_observed(window: Window) -> list[dict]:
    """This tenant's own unpriced models, not the whole price book's.

    Intersects what ClickHouse saw as `cost_basis = 'unpriced'` in the window
    with Postgres's global `UnpricedModel` table, so a tenant only ever sees a
    model it actually ran -- never one that merely exists on the table because
    some other tenant hit it first.
    """
    seen_rows = TenantQuery(window.tenant_id).run(
        UNPRICED_MODELS_OBSERVED, {"start": window.start, "end": window.end}
    )
    seen = {r["model"] for r in seen_rows if r.get("model")}
    if not seen:
        return []

    # Local import: pricing is a separate Django app and queries.py is
    # imported before app loading completes in some management-command
    # contexts, the same reason resolve_developer_id imports tenants.models
    # inside its own function rather than at module scope.
    from pricing.models import UnpricedModel

    rows = (
        UnpricedModel.objects.filter(model__in=seen, resolved_at__isnull=True)
        .order_by("provider", "model")
        .values("provider", "model", "first_seen_at")
    )
    return [
        {
            "provider": row["provider"],
            "model": row["model"],
            "first_seen_at": row["first_seen_at"].isoformat(),
        }
        for row in rows
    ]


def tool_acceptance(window: Window) -> list[dict]:
    rows = TenantQuery(window.tenant_id).run(
        TOOL_ACCEPTANCE, {"start": window.start, "end": window.end}
    )
    out = []
    for row in rows:
        total = row["accepted"] + row["rejected"]
        out.append(
            {
                "tool_name": row["tool_name"],
                "accepted": row["accepted"],
                "rejected": row["rejected"],
                "accept_rate": round(100.0 * row["accepted"] / total, 2) if total else None,
            }
        )
    return out


def cost_over_time(
    window: Window,
    *,
    granularity: str = "day",
    group_by: str = "model",
    max_series: int = MAX_SERIES,
) -> dict:
    """Bucketed spend, stacked by one dimension.

    Returns explicit bucket boundaries alongside the values so a chart cannot
    misalign them, and folds the tail into `__other__` rather than truncating --
    a stacked total that silently omits series is worse than a crowded one.
    """
    bucket = _BUCKET.get(granularity)
    group_expr = _GROUP_BY.get(group_by)
    if bucket is None:
        raise ValueError(f"Unsupported granularity {granularity!r}")
    if group_expr is None:
        raise ValueError(f"Unsupported group_by {group_by!r}")

    rows = TenantQuery(window.tenant_id).run(
        COST_OVER_TIME.format(bucket=bucket, group_expr=group_expr),
        {"start": window.start, "end": window.end},
    )

    totals: dict[str, int] = {}
    for row in rows:
        totals[row["series"]] = totals.get(row["series"], 0) + row["cost_usd_micros"]
    top = {name for name, _ in sorted(totals.items(), key=lambda kv: -kv[1])[:max_series]}

    buckets: dict[str, dict[str, int]] = {}
    for row in rows:
        name = row["series"] if row["series"] in top else OTHER
        key = row["bucket"].isoformat()
        buckets.setdefault(key, {})
        buckets[key][name] = buckets[key].get(name, 0) + row["cost_usd_micros"]

    return {
        "granularity": granularity,
        "group_by": group_by,
        "unit": "usd_micros",
        "estimated": True,
        # Ordered by spend, descending. Alphabetical put haiku above opus in a
        # chart whose entire point is which model costs the most.
        "series": [name for name, _ in sorted(totals.items(), key=lambda kv: -kv[1]) if name in top]
        + ([OTHER] if len(totals) > len(top) else []),
        "buckets": [
            {"bucket_start": key, "values": values} for key, values in sorted(buckets.items())
        ],
    }


# ---------------------------------------------------------------------------
# Model A/B comparison
#
# Ports CodeBurn's `compare-stats.ts` metric set (one-shot rate, retry rate,
# cost/call, cache hit rate -- credited in LICENSING.md's CodeBurn section, the
# same convention `_MODEL_REPO_FLOW`'s NOTICE reference uses). It does not carry
# over one-shot/retry rate itself: those are inferred client-side from JSONL
# turn structure (a turn "retried" if the transcript shows more than one
# assistant call before an edit landed) and from a regex over assistant prose
# for self-correction -- text CLAUDE.md invariant 9 forbids this codebase from
# ever collecting. What Tokenomics has instead is `agg_session_tool_call.success`, a
# real reported outcome per tool call, and real per-session line-edit ranges --
# so `tool_failure_rate` and `tool_calls_per_session` replace CodeBurn's guessed
# metrics with measured ones, and `edited_lines`/`cost_per_edited_line` have no
# CodeBurn equivalent at all.
#
# Model grain only, never per-developer: CLAUDE.md is explicit that a model name
# carries no `Scope`-shaped privacy floor, so this whole section takes a bare
# `Window`. The floor below is a statistics one -- a model with a handful of
# requests makes a noisy bar on a comparison chart -- and it is still enforced
# in SQL, in the spirit of invariant 8, so a below-floor model's raw request
# count never reaches the web process on its own.
# ---------------------------------------------------------------------------

MODEL_COMPARE_FLOOR = 20

# One row per model that appears anywhere in the window, however small. Read
# first, in Python, to decide which models clear the floor -- the fold itself
# then happens in the queries below via a bound `kept_models` array, never by
# reassembling already-merged numbers in Python (that would double-count a
# session that used two different below-floor models).
MODEL_COMPARE_MODEL_COUNTS = """
SELECT
    model,
    countMerge(requests) AS requests
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
GROUP BY model
"""

# Core spend and token figures, model grain. `agg_developer_daily` is already
# person-subject only (`analytics.tasks._DEVELOPER_DAILY` filters
# `subject_type = 'person'` at rollup-build time), which is exactly "this
# tenant's own sessions" -- a production agent's traffic never lands here.
#
# The fold happens inside the GROUP BY, not after it: `uniqMerge(sessions)`
# has to re-merge the underlying uniq state for every row assigned to
# `__other__`, or a session that touched two folded models would be counted
# twice in the total. Grouping directly on the folded expression is what makes
# that re-merge exact instead of an approximation.
MODEL_COMPARE_CORE = """
SELECT
    if(has({kept_models:Array(String)}, model), model, '__other__') AS model,
    countMerge(requests)               AS requests,
    uniqMerge(sessions)                AS sessions,
    sumMerge(cost_usd_derived_micros)  AS cost_usd_micros,
    sumMerge(input_tokens)             AS input_tokens,
    sumMerge(output_tokens)            AS output_tokens,
    sumMerge(cache_read_tokens)        AS cache_read_tokens
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
GROUP BY model
ORDER BY cost_usd_micros DESC
"""

# Real tool-call outcomes, joined to the model that was in flight when the call
# happened -- the two tables migration 0022 built for the single-session stats
# strip (`analytics.sessions.session_panel`), read here at tenant-window grain
# instead of one session at a time. `agg_session_step` carries the model per
# (session, tool, turn, step); `agg_session_tool_call` carries the outcome per
# (session, tool, call_id) with `turn`/`step` as an `any` state alongside it
# (0022's own comment: joining the two at read time by (turn, step) is cheap,
# folding them into one table at write time would mean picking one grain and
# losing the other). A Claude Code `tool_result` with no id at all -- 0022's
# other documented gap -- never reaches `agg_session_tool_call`, so those calls
# are undercounted here exactly as they are missing from `session_panel`'s own
# per-step tool list; there is no second, unscoped path to fetch them from
# `fact_tool_result` instead without losing the model join.
#
# Both subqueries bound themselves to sessions with at least one request in the
# window via `fact_api_request FINAL` -- required because `agg_session_step`/
# `agg_session_tool_call` carry no `day` column of their own to filter on.
MODEL_COMPARE_TOOL_STATS = """
SELECT
    if(has({kept_models:Array(String)}, step_model.model), step_model.model, '__other__') AS model,
    sum(step_calls.call_count)   AS tool_calls,
    sum(step_calls.failed_count) AS tool_failures
FROM (
    SELECT
        session_id, tool, turn, step,
        anyLastMerge(model) AS model
    FROM agg_session_step
    WHERE tenant_id = {tenant_id:String}
      AND session_id IN (
          SELECT DISTINCT session_id
          FROM v_fact_billable(tenant_id = {tenant_id:String})
          WHERE tenant_id = {tenant_id:String}
            AND toDate(ts) BETWEEN {start:Date} AND {end:Date}
            AND subject_type = 'person'
      )
    GROUP BY session_id, tool, turn, step
) AS step_model
INNER JOIN (
    SELECT
        session_id, tool, turn, step,
        count()               AS call_count,
        countIf(success = 0)  AS failed_count
    FROM (
        SELECT
            session_id, tool, call_id,
            anyMerge(turn)         AS turn,
            anyMerge(step)         AS step,
            anyLastMerge(success)  AS success
        FROM agg_session_tool_call
        WHERE tenant_id = {tenant_id:String}
          AND session_id IN (
              SELECT DISTINCT session_id
              FROM v_fact_billable(tenant_id = {tenant_id:String})
              WHERE tenant_id = {tenant_id:String}
                AND toDate(ts) BETWEEN {start:Date} AND {end:Date}
                AND subject_type = 'person'
          )
        GROUP BY session_id, tool, call_id
    )
    GROUP BY session_id, tool, turn, step
) AS step_calls
ON  step_model.session_id = step_calls.session_id
AND step_model.tool       = step_calls.tool
AND step_model.turn       = step_calls.turn
AND step_model.step       = step_calls.step
WHERE step_model.model != ''
GROUP BY model
"""

# Every session's dominant model (most requests in the window), for the
# Postgres line-edit join below. Deliberately session grain, not (turn, step)
# grain like the tool-call join above: `SessionLineEdit` carries no turn/step
# of its own (`ingest.models.SessionLineEdit`), only a session and a path, so
# there is no finer join key available for it to land on.
MODEL_COMPARE_SESSION_MODEL = """
SELECT session_id, argMax(model, requests) AS model
FROM (
    SELECT session_id, model, count() AS requests
    FROM v_fact_billable(tenant_id = {tenant_id:String})
    WHERE tenant_id = {tenant_id:String}
      AND toDate(ts) BETWEEN {start:Date} AND {end:Date}
      AND subject_type = 'person'
    GROUP BY session_id, model
)
GROUP BY session_id
"""


def _model_compare_edited_lines(window: Window, kept_models: list[str]) -> dict[str, int]:
    """Lines edited per model, the one join in this feature not done in SQL.

    `SessionLineEdit` (`ingest.models`) is Postgres-only -- there has never been
    a ClickHouse mirror of line ranges, unlike commits or file touches, so this
    cannot be folded into `MODEL_COMPARE_CORE` the way everything else is. A
    session's dominant model (`MODEL_COMPARE_SESSION_MODEL`, above) stands in
    for "the model that produced this session's edits": the same simplification
    CodeBurn's own `primaryTurnModel` makes at turn grain, coarsened to session
    grain here because Tokenomics's line-edit rows carry no turn/step to join on more
    precisely. This is never treated as a second, unscoped ClickHouse read --
    the only ClickHouse query here is `MODEL_COMPARE_SESSION_MODEL`, run through
    `TenantQuery` like everything else in this module; only the join against
    Postgres happens outside SQL, because there is no single store to join it
    in.
    """
    from ingest.models import SessionLineEdit

    session_rows = TenantQuery(window.tenant_id).run(
        MODEL_COMPARE_SESSION_MODEL, {"start": window.start, "end": window.end}
    )
    if not session_rows:
        return {}

    session_model = {
        row["session_id"]: (row["model"] if row["model"] in kept_models else OTHER)
        for row in session_rows
    }

    # A synthetic, non-numeric tenant id (the query-layer test suite's own
    # convention) belongs to no Postgres tenant -- see
    # `withheld_developer_ids`'s identical guard for the same reasoning.
    if not str(window.tenant_id).isdigit():
        return {}

    edits = SessionLineEdit.objects.filter(
        tenant_id=window.tenant_id,
        session__session_id__in=list(session_model.keys()),
        observed_at__date__gte=window.start,
        observed_at__date__lte=window.end,
    ).select_related("session")

    # Union per (session, path) before counting, exactly like
    # `ingest.views`'s own line-attribution endpoint: two overlapping edits to
    # the same file in the same session must not inflate the count of lines
    # actually touched.
    lines_by_session_path: dict[tuple[str, str], set[int]] = {}
    for edit in edits:
        key = (edit.session.session_id, edit.path)
        lines_by_session_path.setdefault(key, set()).update(edit.as_lines())

    edited_by_model: dict[str, int] = {}
    for (session_id, _path), lines in lines_by_session_path.items():
        model = session_model.get(session_id)
        if model is None:
            continue
        edited_by_model[model] = edited_by_model.get(model, 0) + len(lines)
    return edited_by_model


def _ratio_metric(numerator: int, denominator: int) -> Metric:
    if denominator <= 0:
        # Nothing was measured, not zero -- the same distinction `Metric`'s own
        # docstring draws between an unmeasured figure and a suppressed one.
        return Metric(None, "ratio")
    # Same rounding convention as `tool_acceptance`'s `accept_rate` and
    # `coverage`'s `attributed_pct` -- four places on a 0-1 ratio is the same
    # precision as their two places on a 0-100 percentage.
    return Metric(round(numerator / denominator, 4), "ratio")


def _average_metric(
    numerator: int, denominator: int, unit: str, *, estimated: bool = False
) -> Metric:
    if denominator <= 0:
        return Metric(None, unit, estimated=estimated)
    # Rounded to the nearest whole unit so money stays integer micros
    # (invariant 4) even after division; token and count averages round the
    # same way for one consistent rule rather than a special case per unit.
    return Metric(round(numerator / denominator), unit, estimated=estimated)


def _model_compare_row(core: dict, tool: dict | None, edited_lines: int | None) -> dict:
    requests = core["requests"]
    sessions = core["sessions"]
    cost_micros = core["cost_usd_micros"]
    tool_calls = tool["tool_calls"] if tool else 0
    tool_failures = tool["tool_failures"] if tool else 0

    row = {
        "model": core["model"],
        "requests": Metric(requests, "count").as_dict(),
        "sessions": Metric(sessions, "count").as_dict(),
        "cost": Metric(cost_micros, "usd_micros", estimated=True).as_dict(),
        "cost_per_session": _average_metric(
            cost_micros, sessions, "usd_micros", estimated=True
        ).as_dict(),
        "input_tokens": Metric(core["input_tokens"], "tokens").as_dict(),
        "output_tokens": Metric(core["output_tokens"], "tokens").as_dict(),
        "cache_hit_rate": _ratio_metric(
            core["cache_read_tokens"], core["cache_read_tokens"] + core["input_tokens"]
        ).as_dict(),
        "tool_calls_per_session": _average_metric(tool_calls, sessions, "count").as_dict(),
        "tool_failure_rate": _ratio_metric(tool_failures, tool_calls).as_dict(),
        "avg_output_per_request": _average_metric(
            core["output_tokens"], requests, "tokens"
        ).as_dict(),
    }

    if edited_lines is not None:
        row["edited_lines"] = Metric(edited_lines, "count").as_dict()
        row["cost_per_edited_line"] = _average_metric(
            cost_micros, edited_lines, "usd_micros", estimated=True
        ).as_dict()
    else:
        # Nothing measured, not zero: this tenant may simply not collect line
        # ranges (`SessionLineEdit` is written only when the policy allows it),
        # and reporting a floor of zero lines would understate every model's
        # line-level cost identically rather than admitting the gap.
        row["edited_lines"] = Metric(None, "count").as_dict()
        row["cost_per_edited_line"] = Metric(None, "usd_micros", estimated=True).as_dict()

    return row


def model_compare(window: Window, *, min_requests: int = MODEL_COMPARE_FLOOR) -> dict:
    """Per-model spend and behaviour over the window -- model grain only.

    No `Scope` parameter: CLAUDE.md is explicit that person-suppression does
    not apply at model grain, and this feature adds no repo filter (a v1 scope
    decision, not an oversight -- a repo-scoped model comparison would need the
    same k-anonymity reasoning `REPOSITORY_SUMMARY_FOR_TEAM` already carries,
    and nothing here has been checked against it yet).
    """
    counts = TenantQuery(window.tenant_id).run(
        MODEL_COMPARE_MODEL_COUNTS, {"start": window.start, "end": window.end}
    )
    if not counts:
        return {"results": [], "min_requests": min_requests, "folded_models": 0}

    kept_models = [row["model"] for row in counts if row["requests"] >= min_requests]
    folded_models = len(counts) - len(kept_models)

    params = {"start": window.start, "end": window.end, "kept_models": kept_models}

    core_rows = TenantQuery(window.tenant_id).run(MODEL_COMPARE_CORE, params)
    tool_rows = TenantQuery(window.tenant_id).run(MODEL_COMPARE_TOOL_STATS, params)
    tool_by_model = {row["model"]: row for row in tool_rows}
    edited_by_model = _model_compare_edited_lines(window, kept_models)

    results = [
        _model_compare_row(row, tool_by_model.get(row["model"]), edited_by_model.get(row["model"]))
        for row in core_rows
    ]

    return {
        "results": results,
        "min_requests": min_requests,
        # How many below-floor models are folded into the `__other__` row
        # above, if any -- so a caller who diffs this against `/cost-over-time`
        # is told the row is a fold, not a missing model.
        "folded_models": folded_models,
    }


# Cost for a known page of pull requests, rather than the top N by spend.
#
# The PR list is driven from Postgres so that every pull request in a connected
# repository appears, including the ones no agent touched -- "no AI was used
# here" is an answer, and a list built from `agg_pr_daily` alone cannot give it.
# Matching is completed in Python: this filters on both arrays independently, so
# it over-selects across repositories and the caller pairs them up.
PR_COST_FOR_KEYS = """
SELECT
    pr_number,
    repo_key,
    shown,
    if(shown, sessions_raw, 0)                      AS sessions,
    if(shown, developers_raw, 0)                    AS developers,
    if(shown, cost_raw, 0)                          AS cost_usd_micros,
    if(shown, cost_exact_raw, 0)                    AS cost_exact_micros,
    if(shown, cost_inferred_strong_raw, 0)          AS cost_inferred_strong_micros,
    if(shown, cost_inferred_weak_raw, 0)            AS cost_inferred_weak_micros,
    if(shown, input_raw, 0)                         AS input_tokens,
    if(shown, output_raw, 0)                        AS output_tokens,
    last_activity
FROM (
    SELECT
        pr_number,
        repo_key,
        uniqMerge(developers) >= {min_group:UInt8}   AS shown,
        uniqMerge(sessions)                          AS sessions_raw,
        uniqMerge(developers)                        AS developers_raw,
        sumMerge(cost_usd_derived_micros)            AS cost_raw,
        sumMerge(cost_exact_micros)                  AS cost_exact_raw,
        sumMerge(cost_inferred_strong_micros)        AS cost_inferred_strong_raw,
        sumMerge(cost_inferred_weak_micros)          AS cost_inferred_weak_raw,
        sumMerge(input_tokens)                       AS input_raw,
        sumMerge(output_tokens)                      AS output_raw,
        max(last_activity)                           AS last_activity
    FROM agg_pr_daily
    WHERE tenant_id = {tenant_id:String}
      AND day BETWEEN {start:Date} AND {end:Date}
      AND repo_key IN {repo_keys:Array(String)}
      AND pr_number IN {pr_numbers:Array(UInt32)}
    GROUP BY pr_number, repo_key
)
"""


def pr_cost_for_keys(
    window: Window, repo_keys: list[str], pr_numbers: list[int], min_group: int = 1
) -> dict[tuple[str, int], dict]:
    """Cost indexed by (repo_key, pr_number) for the given page."""
    if not repo_keys or not pr_numbers:
        return {}
    rows = TenantQuery(window.tenant_id).run(
        PR_COST_FOR_KEYS,
        {
            "start": window.start,
            "end": window.end,
            "repo_keys": repo_keys,
            "pr_numbers": pr_numbers,
            "min_group": min_group,
        },
    )
    return {(row["repo_key"], int(row["pr_number"])): row for row in rows}


# Spend per repository and developer, across every branch, whether or not a
# pull request exists. One row per repository a developer touched, not one per
# branch -- a repo worked on branch by branch would otherwise occupy as many
# rows as it has branches and never state what the repository cost in total.
# The per-PR view answers "what did this change cost"; this answers "where is
# the time going", which a PR-only breakdown cannot answer at all -- most
# agent work never reaches a pull request.
# One row per repository, not per repository and developer.
#
# The per-developer grain made this page answer "who spent what, where", which
# is the developers page's question asked with extra steps: a repository with
# twenty-four people on it occupied twenty-four rows and never once stated what
# the repository cost. It also made the k-anonymity floor meaningless -- a group
# keyed by developer_id contains exactly one developer, so `uniq(developer_id)`
# was always 1 and the floor either passed everything or emptied the page.
#
# Grouped by repository, `uniq(developer_id)` is the number of people who
# actually worked on it, so the floor now means what it says: a repository fewer
# than k people touched does not appear. The names travel separately, and only
# when the policy allows individuals at all.
REPOSITORY_SUMMARY = """
SELECT
    repo_key,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    uniqMerge(pull_requests)               AS pull_requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens,
    uniq(developer_id)                     AS developer_count
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  -- A rootcommit: key is a local checkout with no remote, not organisation
  -- work -- see Scope.local_repos_allowed. show_local is a trusted,
  -- server-computed role check, not user input, so this is a suppression
  -- condition in the same family as the HAVING floor below, not a filter
  -- built from anything the caller sent.
  AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
  -- Unconditional, unlike the line above: __unscoped__ is not a repository
  -- anyone can be shown, it is the bucket a session lands in when it was
  -- somewhere the organisation does not collect. Its cost still counts in
  -- every total; it just has no row in a list of repositories.
  AND repo_key != '__unscoped__'
GROUP BY repo_key
HAVING developer_count >= {min_group:UInt8}
ORDER BY cost_usd_micros DESC
LIMIT {limit:UInt32}
"""

# A team lead's own roster, not the organisation's -- the gap ultrareview found:
# team scoping reached developer_summary and team_summary but not this one, so
# an INDIVIDUAL-policy team_lead saw every developer's name and cost across
# every team through /repositories.
#
# agg_repo_developer_daily carries no team_id column, so the roster comes from
# a subquery against agg_developer_daily, which does. That is a real limitation
# worth naming: a developer who moved teams mid-window is filtered by whichever
# team agg_developer_daily's own daily grain associates them with on each given
# day, not by their team at read time -- the same staleness the ladder already
# accepts everywhere else team_id is read from a rollup rather than looked up
# live. A schema change adding team_id directly to this table would remove the
# subquery and the staleness together; not attempted here.
REPOSITORY_SUMMARY_FOR_TEAM = """
SELECT
    repo_key,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    uniqMerge(pull_requests)               AS pull_requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens,
    uniq(developer_id)                     AS developer_count
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
  -- Unconditional, unlike the line above: __unscoped__ is not a repository
  -- anyone can be shown, it is the bucket a session lands in when it was
  -- somewhere the organisation does not collect. Its cost still counts in
  -- every total; it just has no row in a list of repositories.
  AND repo_key != '__unscoped__'
  AND developer_id IN (
      SELECT developer_id
      FROM agg_developer_daily
      WHERE tenant_id = {tenant_id:String}
        AND day BETWEEN {start:Date} AND {end:Date}
        AND team_id = {team_id:String}
  )
GROUP BY repo_key
HAVING developer_count >= {min_group:UInt8}
ORDER BY cost_usd_micros DESC
LIMIT {limit:UInt32}
"""

# Who to show a face for, biggest spender first. Runs only when the policy
# allows individuals: under a team-only policy no identity may cross the
# ClickHouse boundary at all, so this query is not run rather than run and
# filtered -- which is invariant 8, and is how these endpoints came to leak
# `user_email` to any member once before.
#
# `LIMIT 6 BY repo_key` caps the names fetched per repository. The count shown
# beside the faces comes from developer_count above, which is the true uniq over
# everyone, so capping here changes how many portraits are drawn and never what
# the "+N more" adds up to.
REPOSITORY_CONTRIBUTORS = """
SELECT
    repo_key,
    developer_id,
    any(user_email)                        AS user_email,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
  -- Unconditional, unlike the line above: __unscoped__ is not a repository
  -- anyone can be shown, it is the bucket a session lands in when it was
  -- somewhere the organisation does not collect. Its cost still counts in
  -- every total; it just has no row in a list of repositories.
  AND repo_key != '__unscoped__'
  -- Developers who objected to individual reporting. Dropped rather than
  -- anonymised because nothing in this response's totals is derived from these
  -- rows -- see `withheld_developer_ids`. `has` rather than `NOT IN` so an
  -- empty list matches nothing instead of behaving like an empty tuple.
  AND NOT has({withheld:Array(String)}, developer_id)
GROUP BY repo_key, developer_id
ORDER BY repo_key ASC, cost_usd_micros DESC
LIMIT 6 BY repo_key
"""

REPOSITORY_CONTRIBUTORS_FOR_TEAM = """
SELECT
    repo_key,
    developer_id,
    any(user_email)                        AS user_email,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
  -- Unconditional, unlike the line above: __unscoped__ is not a repository
  -- anyone can be shown, it is the bucket a session lands in when it was
  -- somewhere the organisation does not collect. Its cost still counts in
  -- every total; it just has no row in a list of repositories.
  AND repo_key != '__unscoped__'
  AND developer_id IN (
      SELECT developer_id
      FROM agg_developer_daily
      WHERE tenant_id = {tenant_id:String}
        AND day BETWEEN {start:Date} AND {end:Date}
        AND team_id = {team_id:String}
  )
  -- Developers who objected to individual reporting. Dropped rather than
  -- anonymised because nothing in this response's totals is derived from these
  -- rows -- see `withheld_developer_ids`. `has` rather than `NOT IN` so an
  -- empty list matches nothing instead of behaving like an empty tuple.
  AND NOT has({withheld:Array(String)}, developer_id)
GROUP BY repo_key, developer_id
ORDER BY repo_key ASC, cost_usd_micros DESC
LIMIT 6 BY repo_key
"""


def repository_summary(window: Window, scope: Scope, limit: int = 500) -> list[dict]:
    named = scope.individuals_allowed
    if scope.unresolved_team_lead:
        # Same reasoning as developer_summary/team_summary: a team_lead with no
        # team must not fall through to an org-wide answer just because
        # team_id being unset means "unrestricted" for every other role.
        return []

    params = {
        "start": window.start,
        "end": window.end,
        "min_group": scope.min_group,
        "limit": limit,
        "show_local": int(scope.local_repos_allowed),
    }
    if scope.team_id:
        params["team_id"] = scope.team_id
        sql = REPOSITORY_SUMMARY_FOR_TEAM
    else:
        sql = REPOSITORY_SUMMARY

    rows = TenantQuery(window.tenant_id).run(sql, params)
    mix = model_mix(window, by_developer=False)
    faces = _contributors(window, scope, params) if named else {}

    results = [
        {
            "repo_key": row["repo_key"],
            "developers": faces.get(row["repo_key"], []),
            # The true count, which is what "+N more" is computed from. It is
            # published even under a team-only policy: how many people worked on
            # a repository is the aggregate the policy permits, and it is the
            # number the k-floor above was already checked against.
            "developer_count": row["developer_count"],
            "sessions": row["sessions"],
            "requests": row["requests"],
            # Zero is the interesting case: work on this repository that never
            # reached a pull request, which the per-PR page cannot show at all.
            "pull_requests": row["pull_requests"],
            "models": mix.get((row["repo_key"], ""), []),
            "cost": Metric(row["cost_usd_micros"], "usd_micros", estimated=True).as_dict(),
            "input_tokens": Metric(row["input_tokens"], "tokens").as_dict(),
            "output_tokens": Metric(row["output_tokens"], "tokens").as_dict(),
            "cache_read_tokens": Metric(row["cache_read_tokens"], "tokens").as_dict(),
        }
        for row in rows
    ]
    return results


def _contributors(window: Window, scope: Scope, params: dict) -> dict[str, list[dict]]:
    """The faces to draw per repository, most expensive first."""
    sql = REPOSITORY_CONTRIBUTORS_FOR_TEAM if scope.team_id else REPOSITORY_CONTRIBUTORS
    rows = TenantQuery(window.tenant_id).run(
        sql, {k: v for k, v in params.items() if k != "limit" and k != "min_group"}
    )
    people = [
        {"developer_id": row["developer_id"], "user_email": row["user_email"]} for row in rows
    ]
    attach_avatars(window.tenant_id, people)

    grouped: dict[str, list[dict]] = {}
    for row, person in zip(rows, people, strict=True):
        grouped.setdefault(row["repo_key"], []).append(person)
    return grouped


def attach_avatars(tenant_id: str, rows: list[dict]) -> None:
    """Portraits come from Postgres, never from the fact store.

    ClickHouse carries a developer_id and nothing else about the person; who
    they are is control-plane data. Mirroring a display attribute into the
    facts would leave it stale the moment somebody edits it, and every row here
    already costs one dictionary lookup rather than a query.

    Scoped to the tenant for the same reason every other lookup is: a
    developer_id is a number that arrives from a query result, and resolving one
    without the tenant filter would let a foreign id resolve to a real face.
    """
    ids = {row["developer_id"] for row in rows if str(row["developer_id"]).isdigit()}
    if not ids:
        for row in rows:
            row["avatar_url"] = ""
        return

    avatars = {
        str(pk): url
        for pk, url in IdentityUser.objects.filter(tenant_id=tenant_id, pk__in=ids).values_list(
            "pk", "developer__avatar_url"
        )
        if url
    }
    for row in rows:
        row["avatar_url"] = avatars.get(str(row["developer_id"]), "")


# Total tokens processed in the window, for the overview tile.
#
# Attribution used to mean "landed on a pull request", and the overview still
# led with the share that had not. That is the wrong question now: most agent
# work never touches a PR, so the figure read as a failure when it was just a
# description of how people work. Tokens answer "how much did we actually do",
# which is what the tile beside total spend should say.
TOTAL_TOKENS = """
SELECT
    sumMerge(input_tokens)      AS input_tokens,
    sumMerge(output_tokens)     AS output_tokens,
    sumMerge(cache_read_tokens) AS cache_read_tokens
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
"""


def total_tokens(window: Window) -> dict:
    rows = TenantQuery(window.tenant_id).run(
        TOTAL_TOKENS, {"start": window.start, "end": window.end}
    )
    row = rows[0] if rows else {}
    inp = row.get("input_tokens") or 0
    out = row.get("output_tokens") or 0
    cached = row.get("cache_read_tokens") or 0
    return {
        "total": Metric(inp + out + cached, "tokens").as_dict(),
        "input": Metric(inp, "tokens").as_dict(),
        "output": Metric(out, "tokens").as_dict(),
        # Broken out because it dominates: cache reads were 98% of a real
        # week's tokens, so a single total without it looks implausible.
        "cache_read": Metric(cached, "tokens").as_dict(),
    }


MODEL_MIX = """
SELECT
    repo_key,
    developer_id,
    model,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    countMerge(requests)                   AS requests
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
GROUP BY repo_key, developer_id, model
"""

# A model below this share of a row is noise -- an auxiliary call that touched
# the repo for a few tokens. Listing it beside the model that did the work
# misrepresents both.
#
# Measured on spend *or* on requests, and the "or" is the point. Spend alone
# structurally hides cheap models: a team that routes a third of its work to
# Mistral still spends a few percent of its bill there, so a cost-only floor
# reported that team as running Claude exclusively. Which models a team uses and
# which models cost it money are two different questions, and the mix column is
# read for the first one.
MODEL_SHARE_FLOOR = 0.05


def significant_models(costs: dict[str, int], calls: dict[str, int]) -> list[str]:
    """Models that actually did the work, most expensive first.

    One implementation, because there were two: this rule is applied to the
    repository list and again to the repository and pull-request detail pages,
    and when the floor changed only one of them moved. The list said a team ran
    five vendors while the detail page for the same repository said it ran two.
    """
    spend = sum(costs.values())
    requests = sum(calls.values())
    ranked = sorted(costs.items(), key=lambda kv: -kv[1])
    keep = [
        name
        for name, cost in ranked
        if (spend and cost / spend >= MODEL_SHARE_FLOOR)
        or (requests and calls.get(name, 0) / requests >= MODEL_SHARE_FLOOR)
    ]
    # Never empty: if every model is below both floors the biggest one still did
    # the work, and an empty cell would read as "no model".
    return keep or ([ranked[0][0]] if ranked else [])


def model_mix(window: Window, *, by_developer: bool) -> dict[tuple, list[str]]:
    """Significant models per row, most expensive first."""
    rows = TenantQuery(window.tenant_id).run(MODEL_MIX, {"start": window.start, "end": window.end})
    costs: dict[tuple, dict[str, int]] = {}
    calls: dict[tuple, dict[str, int]] = {}
    for row in rows:
        key = (row["repo_key"], row["developer_id"]) if by_developer else (row["repo_key"], "")
        model = row["model"]
        costs.setdefault(key, {})[model] = costs.setdefault(key, {}).get(model, 0) + (
            row["cost_usd_micros"] or 0
        )
        calls.setdefault(key, {})[model] = calls.setdefault(key, {}).get(model, 0) + (
            row["requests"] or 0
        )

    return {key: significant_models(by_model, calls[key]) for key, by_model in costs.items()}


SEAT_COVERED_BY_DEVELOPER = """
SELECT
    developer_id,
    sumMerge(cost_subscription_micros) AS seat_covered_micros
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND developer_id != ''
GROUP BY developer_id
"""


def seat_covered_by_developer(window: Window) -> dict[str, int]:
    """Per-token value of each developer's seat-covered work.

    No suppression floor here, and deliberately: the caller is the seat ledger,
    which decides what may be shown by role and by objection status before any
    of it reaches a response. Applying a group floor to the input would corrupt
    the organisation's idle total, which is not personal data and has to
    reconcile with the invoice.
    """
    rows = TenantQuery(window.tenant_id).run(
        SEAT_COVERED_BY_DEVELOPER, {"start": window.start, "end": window.end}
    )
    return {row["developer_id"]: row["seat_covered_micros"] or 0 for row in rows}


ORG_COST_SPLIT = """
SELECT
    sumMerge(cost_usd_derived_micros)      AS metered_micros,
    sumMerge(cost_subscription_micros)     AS seat_covered_micros
FROM agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
"""


def org_cost_split(window: Window) -> tuple[int, int]:
    """(metered, seat-covered) for the window."""
    rows = TenantQuery(window.tenant_id).run(
        ORG_COST_SPLIT, {"start": window.start, "end": window.end}
    )
    row = rows[0] if rows else {}
    return row.get("metered_micros") or 0, row.get("seat_covered_micros") or 0


# ---------------------------------------------------------------------------
# Spend-flow Sankey
#
# Two privacy-separated blocks, never merged: `person` (model/developer ->
# repo) carries `Scope` suppression on the developer-named mode, `agent`
# (service -> model/repo-or-PR) carries none at all -- 0024's "privacy
# controls apply to the person side only" holds here too, so the agent block
# has no `suppressed` key anywhere near it, not even one hardcoded to False.
# A caller who cannot see a name must never be able to reconstruct one by
# lining up a person flow against an agent flow that happens to share a repo
# node, which is why the two are returned as siblings and the SPA is told
# (SpendFlowChart's own contract) to render them as two stacked charts and
# never merge their nodes into one graph.
#
# Top-8-per-axis + `__other__` fold ports codeburn's `spend-flow.ts`
# (`buildNodes` / the link-rolling loop in `computeSpendFlow`): fold each axis
# independently first, then re-key every cell onto the folded ids and sum, so
# `__other__`'s link total is always exactly what it swallowed rather than a
# separate estimate of it. See NOTICE for the attribution this owes CodeBurn.
# ---------------------------------------------------------------------------

TOP_NODE_LIMIT = 8

_SPEND_FLOW_LABELS = {OTHER: "Other", UNALLOCATED: "Unallocated", WITHHELD: "Withheld"}

# A team lead's own roster, the same join `REPOSITORY_SUMMARY_FOR_TEAM` uses:
# `agg_repo_developer_daily` carries no `team_id` column, so team membership is
# resolved live from `agg_developer_daily`. Applied to both the cell query and
# the repo-developer-count query below it, like `REPOSITORY_SUMMARY_FOR_TEAM`'s
# own floor -- a team lead's k-anonymity floor is computed over their team's
# rows, not the organisation's.
_SPEND_FLOW_TEAM_FILTER = """
  AND developer_id IN (
      SELECT developer_id
      FROM agg_developer_daily
      WHERE tenant_id = {tenant_id:String}
        AND day BETWEEN {start:Date} AND {end:Date}
        AND team_id = {team_id:String}
  )
"""

# Repos below the k-anonymity floor fold to `__other__` here, in SQL, before a
# single row crosses the ClickHouse boundary -- invariant 8. The fold has to
# happen in a subquery rather than the same SELECT that computes it: referring
# to an aliased column a second time in the same grouped SELECT resolves to the
# alias, not the source column (`analytics.detail`'s docstring found this the
# hard way), so `developer_count` is joined in one level down and folded one
# level up from where it is computed.
_MODEL_REPO_FLOW = """
SELECT
    model,
    folded_repo AS repo_key,
    sum(cost_usd_micros) AS cost_usd_micros
FROM (
    SELECT
        cells.model AS model,
        if(rc.developer_count >= {min_group:UInt8}, cells.repo_key, '__other__') AS folded_repo,
        cells.cost_usd_micros AS cost_usd_micros
    FROM (
        SELECT
            model,
            repo_key,
            sumMerge(cost_usd_derived_micros) AS cost_usd_micros
        FROM agg_repo_developer_daily
        WHERE tenant_id = {tenant_id:String}
          AND day BETWEEN {start:Date} AND {end:Date}
          AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
          AND repo_key != '__unscoped__'
          %(team_filter)s
        GROUP BY model, repo_key
    ) AS cells
    LEFT JOIN (
        SELECT repo_key, uniq(developer_id) AS developer_count
        FROM agg_repo_developer_daily
        WHERE tenant_id = {tenant_id:String}
          AND day BETWEEN {start:Date} AND {end:Date}
          AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
          AND repo_key != '__unscoped__'
          %(team_filter)s
        GROUP BY repo_key
    ) AS rc ON rc.repo_key = cells.repo_key
)
GROUP BY model, folded_repo
"""

# Same shape as `_MODEL_REPO_FLOW`, plus the `__withheld__` fold
# `analytics.detail` uses for a developer who objected to individual
# reporting: their spend stays in the total and their identity does not.
_DEVELOPER_REPO_FLOW = """
SELECT
    folded_developer AS developer_id,
    folded_repo AS repo_key,
    sum(cost_usd_micros) AS cost_usd_micros
FROM (
    SELECT
        if(has({withheld:Array(String)}, cells.developer_id), '__withheld__', cells.developer_id)
                                                                        AS folded_developer,
        if(rc.developer_count >= {min_group:UInt8}, cells.repo_key, '__other__') AS folded_repo,
        cells.cost_usd_micros AS cost_usd_micros
    FROM (
        SELECT
            developer_id,
            repo_key,
            sumMerge(cost_usd_derived_micros) AS cost_usd_micros
        FROM agg_repo_developer_daily
        WHERE tenant_id = {tenant_id:String}
          AND day BETWEEN {start:Date} AND {end:Date}
          AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
          AND repo_key != '__unscoped__'
          %(team_filter)s
        GROUP BY developer_id, repo_key
    ) AS cells
    LEFT JOIN (
        SELECT repo_key, uniq(developer_id) AS developer_count
        FROM agg_repo_developer_daily
        WHERE tenant_id = {tenant_id:String}
          AND day BETWEEN {start:Date} AND {end:Date}
          AND ({show_local:UInt8} = 1 OR NOT startsWith(repo_key, 'rootcommit:'))
          AND repo_key != '__unscoped__'
          %(team_filter)s
        GROUP BY repo_key
    ) AS rc ON rc.repo_key = cells.repo_key
)
GROUP BY folded_developer, folded_repo
"""

# No `min_group`, no team filter, no withheld fold anywhere below -- agent
# spend is not personal data and a service name is declared, not inferred, so
# there is no confidence ladder and no floor to enforce
# (docs/subject-model.md).
_AGENT_SERVICE_MODEL_FLOW = """
SELECT
    agent_service,
    model,
    sumMerge(cost_usd_derived_micros) AS cost_usd_micros
FROM agg_agent_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
GROUP BY agent_service, model
"""

_AGENT_SERVICE_REPO_FLOW = """
SELECT
    agent_service,
    repo_key,
    pr_number,
    sumMerge(cost_usd_derived_micros) AS cost_usd_micros
FROM agg_agent_repo_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
GROUP BY agent_service, repo_key, pr_number
"""


def _spend_flow_sort_key(item: tuple[str, int]) -> tuple[int, str]:
    # Cost descending, name ascending as the tiebreak: a deterministic order is
    # what makes "top 8" a stable answer instead of one that reshuffles between
    # two otherwise-identical requests.
    name, cost = item
    return (-cost, name)


def _fold_axis(totals: dict[str, int], kind: str) -> tuple[list[dict], dict[str, str]]:
    """Top-8 + `__other__` fold for one axis of one flow.

    A reserved key already produced upstream by the SQL above (`__other__`
    from the k-anonymity fold, `__withheld__`) competes for a top-8 slot on
    its own merits like any other node; it only becomes `__other__` here if it
    ranks below the cut, exactly like anything else would.
    """
    ordered = sorted(totals.items(), key=_spend_flow_sort_key)
    top, rest = ordered[:TOP_NODE_LIMIT], ordered[TOP_NODE_LIMIT:]

    nodes = [
        {
            "id": f"{kind}:{name}",
            "kind": kind,
            "label": _SPEND_FLOW_LABELS.get(name, name),
            "cost_usd_micros": cost,
        }
        for name, cost in top
    ]
    remap = {name: f"{kind}:{name}" for name, _ in top}

    other_cost = sum(cost for _, cost in rest)
    if other_cost > 0:
        nodes.append(
            {
                "id": f"{kind}:{OTHER}",
                "kind": kind,
                "label": _SPEND_FLOW_LABELS[OTHER],
                "cost_usd_micros": other_cost,
            }
        )
    for name, _ in rest:
        remap[name] = f"{kind}:{OTHER}"

    return nodes, remap


def _fold_flow(cells: list[tuple[str, str, int]], source_kind: str, target_kind: str) -> dict:
    """One Sankey flow: fold each axis to its top 8, then roll the links.

    Links are rolled up strictly after both axes are folded, so a link between
    two folded `__other__` nodes is one row, not eight-times-eight collapsed
    ones -- and `sum(links) == sum(source nodes) == sum(target nodes)` holds
    exactly, because every cell's cost is re-keyed and summed, never dropped.
    """
    source_totals: dict[str, int] = {}
    target_totals: dict[str, int] = {}
    for source, target, cost in cells:
        source_totals[source] = source_totals.get(source, 0) + cost
        target_totals[target] = target_totals.get(target, 0) + cost

    source_nodes, source_remap = _fold_axis(source_totals, source_kind)
    target_nodes, target_remap = _fold_axis(target_totals, target_kind)

    rolled: dict[tuple[str, str], int] = {}
    for source, target, cost in cells:
        key = (source_remap[source], target_remap[target])
        rolled[key] = rolled.get(key, 0) + cost

    links = [
        {"source": source, "target": target, "cost_usd_micros": cost}
        for (source, target), cost in rolled.items()
    ]
    links.sort(key=lambda link: (-link["cost_usd_micros"], link["source"], link["target"]))

    return {"nodes": source_nodes + target_nodes, "links": links}


def _agent_repo_target(repo_key: str, pr_number: int) -> str:
    """The declared target for one agent-side repo/PR row.

    `repo_key = ''` is the reserved `__unallocated__` bucket (invariant 11),
    not a guess -- see `clickhouse/migrations/0027_agent_repo_linkage.sql`. A
    declared PR number narrows a repo row to the pull request it was tagged
    with; without one, the row is reported at the repository grain.
    """
    if not repo_key:
        return UNALLOCATED
    if pr_number:
        return f"{repo_key}#{pr_number}"
    return repo_key


def _spend_flow_person(window: Window, scope: Scope) -> dict:
    if scope.unresolved_team_lead:
        # Same reasoning as developer_summary/repository_summary: a team_lead
        # with no team must not fall through to an org-wide answer just
        # because team_id being unset means "unrestricted" for every other
        # role.
        empty = {"nodes": [], "links": [], "suppressed": False}
        return {"model_repo": empty, "developer_repo": {**empty}}

    team_filter = ""
    params = {
        "start": window.start,
        "end": window.end,
        "min_group": scope.min_group,
        "show_local": int(scope.local_repos_allowed),
    }
    if scope.team_id:
        params["team_id"] = scope.team_id
        team_filter = _SPEND_FLOW_TEAM_FILTER

    model_repo_rows = TenantQuery(window.tenant_id).run(
        _MODEL_REPO_FLOW % {"team_filter": team_filter}, params
    )
    model_repo = _fold_flow(
        [(row["model"], row["repo_key"], row["cost_usd_micros"]) for row in model_repo_rows],
        "model",
        "repo",
    )
    model_repo["suppressed"] = False

    if not scope.individuals_allowed:
        # Same policy state `DeveloperListView` returns: an empty list here
        # would read as "nobody spent anything", which is a different and
        # misleading claim from "this organisation does not show names".
        developer_repo = {
            "nodes": [],
            "links": [],
            "suppressed": True,
            "reason": "individual_reporting_disabled",
            "detail": (
                "Individual developer reporting is disabled by this organisation's "
                "data policy. The model-level flow above is still available."
            ),
        }
    else:
        dev_params = {**params, "withheld": withheld_developer_ids(window.tenant_id)}
        developer_repo_rows = TenantQuery(window.tenant_id).run(
            _DEVELOPER_REPO_FLOW % {"team_filter": team_filter}, dev_params
        )
        developer_repo = _fold_flow(
            [
                (row["developer_id"], row["repo_key"], row["cost_usd_micros"])
                for row in developer_repo_rows
            ],
            "developer",
            "repo",
        )
        developer_repo["suppressed"] = False

    return {"model_repo": model_repo, "developer_repo": developer_repo}


def _spend_flow_agent(window: Window) -> dict:
    params = {"start": window.start, "end": window.end}

    service_model_rows = TenantQuery(window.tenant_id).run(_AGENT_SERVICE_MODEL_FLOW, params)
    service_model = _fold_flow(
        [
            (row["agent_service"], row["model"], row["cost_usd_micros"])
            for row in service_model_rows
        ],
        "service",
        "model",
    )

    service_repo_rows = TenantQuery(window.tenant_id).run(_AGENT_SERVICE_REPO_FLOW, params)
    service_repo = _fold_flow(
        [
            (
                row["agent_service"],
                _agent_repo_target(row["repo_key"], row["pr_number"]),
                row["cost_usd_micros"],
            )
            for row in service_repo_rows
        ],
        "service",
        "repo",
    )

    return {"service_model": service_model, "service_repo": service_repo}


def spend_flow(window: Window, scope: Scope) -> dict:
    """Where the money went: person-side model/developer -> repo, agent-side
    service -> model/repo-or-PR, as two Sankey-ready flows each.

    Integer micros throughout (invariant 4); `estimated` is always True at the
    top level the same way `cost_over_time`'s is, because `cost_usd_derived_micros`
    -- the only figure either side reports -- is always our own derived price,
    never the vendor's.
    """
    return {
        "unit": "usd_micros",
        "estimated": True,
        "window": {"start": window.start.isoformat(), "end": window.end.isoformat()},
        "person": _spend_flow_person(window, scope),
        "agent": _spend_flow_agent(window),
    }
