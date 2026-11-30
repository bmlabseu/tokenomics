"""Repository and pull-request detail: who worked on it, with what, at what cost.

The two subjects share a shape deliberately. A pull request is a repository
question with one more filter on it, and answering them differently would mean
two sets of arithmetic to keep in agreement.

On the seat framing: when everyone who touched the work is on a subscription,
nothing was invoiced. Reporting the derived figure as spend would be wrong, and
reporting zero would throw away the only number that makes the seat decision
reviewable. So both travel: `billed` is money that moved, `seat_covered` is what
the same work would have cost at API rates, and the second is the saving.
"""

from __future__ import annotations

from dataclasses import dataclass

from analytics.queries import (
    Metric,
    Scope,
    TenantQuery,
    Window,
    attach_avatars,
    significant_models,
)

_REPO_DETAIL = """
SELECT
    -- A developer who objected to individual reporting keeps their spend and
    -- loses their name. Anonymised rather than dropped because `_assemble`
    -- sums this response's totals from these very rows: removing them would
    -- quietly reduce the repository's cost, and "retained in aggregate" is
    -- precisely what the objection right preserves. Every withheld developer
    -- collapses onto this one key, which is the aggregate and not a person.
    --
    -- In an outer query over deliberately differently-named columns, because
    -- doing it in the grouped SELECT cannot be made to work. Referring to
    -- `developer_id` twice resolved the second use to the alias just defined --
    -- the literal '__withheld__' -- so `has()` was false and the email came
    -- through beside the anonymised id: the name leaked while the row claimed
    -- to be withholding it. Hoisting the test into its own alias instead is a
    -- cyclic alias and will not compile. `dev_id`/`email` collide with nothing.
    if(has({withheld:Array(String)}, dev_id), '__withheld__', dev_id)
                                           AS developer_id,
    if(has({withheld:Array(String)}, dev_id), '', email)
                                           AS user_email,
    model,
    sessions,
    requests,
    cost_usd_micros,
    cost_metered_micros,
    cost_seat_micros,
    input_tokens,
    output_tokens,
    cache_read_tokens
FROM (
SELECT
    developer_id                           AS dev_id,
    any(user_email)                        AS email,
    model,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_metered_micros)          AS cost_metered_micros,
    sumMerge(cost_seat_micros)             AS cost_seat_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND repo_key = {repo_key:String}
GROUP BY developer_id, model
)
"""

_PR_DETAIL = """
SELECT
    -- A developer who objected to individual reporting keeps their spend and
    -- loses their name. Anonymised rather than dropped because `_assemble`
    -- sums this response's totals from these very rows: removing them would
    -- quietly reduce the repository's cost, and "retained in aggregate" is
    -- precisely what the objection right preserves. Every withheld developer
    -- collapses onto this one key, which is the aggregate and not a person.
    --
    -- In an outer query over deliberately differently-named columns, because
    -- doing it in the grouped SELECT cannot be made to work. Referring to
    -- `developer_id` twice resolved the second use to the alias just defined --
    -- the literal '__withheld__' -- so `has()` was false and the email came
    -- through beside the anonymised id: the name leaked while the row claimed
    -- to be withholding it. Hoisting the test into its own alias instead is a
    -- cyclic alias and will not compile. `dev_id`/`email` collide with nothing.
    if(has({withheld:Array(String)}, dev_id), '__withheld__', dev_id)
                                           AS developer_id,
    if(has({withheld:Array(String)}, dev_id), '', email)
                                           AS user_email,
    model,
    sessions,
    requests,
    cost_usd_micros,
    cost_metered_micros,
    cost_seat_micros,
    input_tokens,
    output_tokens,
    cache_read_tokens
FROM (
SELECT
    developer_id                           AS dev_id,
    any(user_email)                        AS email,
    model,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_metered_micros)          AS cost_metered_micros,
    sumMerge(cost_seat_micros)             AS cost_seat_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_pr_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND repo_key = {repo_key:String}
  AND pr_number = {pr_number:UInt32}
GROUP BY developer_id, model
)
"""


# Team-only variants of the two above. Same columns so `_assemble` needs no
# branch, but the developer grain never leaves ClickHouse: the identity columns
# are constants and the group is keyed by model alone, with the same
# `uniq(developer_id) >= min_group` floor REPOSITORY_SUMMARY uses.
#
# Suppressing in Python instead would mean the named rows had already crossed
# into the web process, which is the thing invariant 8 exists to prevent -- and
# it is how these two endpoints came to return `contributors[].user_email` to
# any member while `/developers` correctly refused.
_REPO_DETAIL_TEAM_ONLY = """
SELECT
    ''                                     AS developer_id,
    ''                                     AS user_email,
    model,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_metered_micros)          AS cost_metered_micros,
    sumMerge(cost_seat_micros)             AS cost_seat_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND repo_key = {repo_key:String}
  -- The floor evaluated once for the whole repository, not per model. Grouping
  -- the outer query by model (needed for the per-model breakdown) and putting
  -- HAVING uniq(developer_id) >= min_group on THAT grouping was wrong: a
  -- repository used by a big model (8 developers) and a small one (3, under a
  -- floor of 5) would silently drop only the small model's row, and the
  -- billed_cost total summed from the survivors read as complete with
  -- suppressed=False. This subquery decides admission for the repository as a
  -- subject, matching REPOSITORY_SUMMARY's grain; the outer query
  -- either returns every model's row or none of them, never a silent subset.
  AND repo_key IN (
      SELECT repo_key
      FROM agg_repo_developer_daily
      WHERE tenant_id = {tenant_id:String}
        AND day BETWEEN {start:Date} AND {end:Date}
        AND repo_key = {repo_key:String}
      GROUP BY repo_key
      HAVING uniq(developer_id) >= {min_group:UInt8}
  )
GROUP BY model
"""

_PR_DETAIL_TEAM_ONLY = """
SELECT
    ''                                     AS developer_id,
    ''                                     AS user_email,
    model,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_metered_micros)          AS cost_metered_micros,
    sumMerge(cost_seat_micros)             AS cost_seat_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_pr_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND repo_key = {repo_key:String}
  AND pr_number = {pr_number:UInt32}
  -- Same reasoning as _REPO_DETAIL_TEAM_ONLY: the floor is decided for the
  -- pull request as a whole, not per model.
  AND pr_number IN (
      SELECT pr_number
      FROM agg_pr_developer_daily
      WHERE tenant_id = {tenant_id:String}
        AND day BETWEEN {start:Date} AND {end:Date}
        AND repo_key = {repo_key:String}
        AND pr_number = {pr_number:UInt32}
      GROUP BY pr_number
      HAVING uniq(developer_id) >= {min_group:UInt8}
  )
GROUP BY model
"""

# A team lead's own roster, not the organisation's -- the other half of the
# same gap: team scoping reached developer_summary/team_summary/repository_summary
# but not repository or PR detail, so an INDIVIDUAL-policy team_lead read
# `contributors[].user_email` for developers on every other team.
#
# agg_repo_developer_daily / agg_pr_developer_daily carry no team_id column, so
# (as in REPOSITORY_SUMMARY_FOR_TEAM) the roster comes from a subquery against
# agg_developer_daily, which does. Same staleness caveat: a developer who moved
# teams mid-window is filtered by whichever team the daily rollup associates
# them with on each given day, not by their team at read time.
_REPO_DETAIL_FOR_TEAM = """
SELECT
    -- A developer who objected to individual reporting keeps their spend and
    -- loses their name. Anonymised rather than dropped because `_assemble`
    -- sums this response's totals from these very rows: removing them would
    -- quietly reduce the repository's cost, and "retained in aggregate" is
    -- precisely what the objection right preserves. Every withheld developer
    -- collapses onto this one key, which is the aggregate and not a person.
    --
    -- In an outer query over deliberately differently-named columns, because
    -- doing it in the grouped SELECT cannot be made to work. Referring to
    -- `developer_id` twice resolved the second use to the alias just defined --
    -- the literal '__withheld__' -- so `has()` was false and the email came
    -- through beside the anonymised id: the name leaked while the row claimed
    -- to be withholding it. Hoisting the test into its own alias instead is a
    -- cyclic alias and will not compile. `dev_id`/`email` collide with nothing.
    if(has({withheld:Array(String)}, dev_id), '__withheld__', dev_id)
                                           AS developer_id,
    if(has({withheld:Array(String)}, dev_id), '', email)
                                           AS user_email,
    model,
    sessions,
    requests,
    cost_usd_micros,
    cost_metered_micros,
    cost_seat_micros,
    input_tokens,
    output_tokens,
    cache_read_tokens
FROM (
SELECT
    developer_id                           AS dev_id,
    any(user_email)                        AS email,
    model,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_metered_micros)          AS cost_metered_micros,
    sumMerge(cost_seat_micros)             AS cost_seat_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_repo_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND repo_key = {repo_key:String}
  AND developer_id IN (
      SELECT developer_id
      FROM agg_developer_daily
      WHERE tenant_id = {tenant_id:String}
        AND day BETWEEN {start:Date} AND {end:Date}
        AND team_id = {team_id:String}
  )
GROUP BY developer_id, model
)
"""

_PR_DETAIL_FOR_TEAM = """
SELECT
    -- A developer who objected to individual reporting keeps their spend and
    -- loses their name. Anonymised rather than dropped because `_assemble`
    -- sums this response's totals from these very rows: removing them would
    -- quietly reduce the repository's cost, and "retained in aggregate" is
    -- precisely what the objection right preserves. Every withheld developer
    -- collapses onto this one key, which is the aggregate and not a person.
    --
    -- In an outer query over deliberately differently-named columns, because
    -- doing it in the grouped SELECT cannot be made to work. Referring to
    -- `developer_id` twice resolved the second use to the alias just defined --
    -- the literal '__withheld__' -- so `has()` was false and the email came
    -- through beside the anonymised id: the name leaked while the row claimed
    -- to be withholding it. Hoisting the test into its own alias instead is a
    -- cyclic alias and will not compile. `dev_id`/`email` collide with nothing.
    if(has({withheld:Array(String)}, dev_id), '__withheld__', dev_id)
                                           AS developer_id,
    if(has({withheld:Array(String)}, dev_id), '', email)
                                           AS user_email,
    model,
    sessions,
    requests,
    cost_usd_micros,
    cost_metered_micros,
    cost_seat_micros,
    input_tokens,
    output_tokens,
    cache_read_tokens
FROM (
SELECT
    developer_id                           AS dev_id,
    any(user_email)                        AS email,
    model,
    uniqMerge(sessions)                    AS sessions,
    countMerge(requests)                   AS requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_metered_micros)          AS cost_metered_micros,
    sumMerge(cost_seat_micros)             AS cost_seat_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    sumMerge(cache_read_tokens)            AS cache_read_tokens
FROM agg_pr_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND repo_key = {repo_key:String}
  AND pr_number = {pr_number:UInt32}
  AND developer_id IN (
      SELECT developer_id
      FROM agg_developer_daily
      WHERE tenant_id = {tenant_id:String}
        AND day BETWEEN {start:Date} AND {end:Date}
        AND team_id = {team_id:String}
  )
GROUP BY developer_id, model
)
"""


@dataclass(frozen=True, slots=True)
class Totals:
    billed: int = 0
    seat: int = 0
    input: int = 0
    output: int = 0
    cache_read: int = 0
    sessions: int = 0
    requests: int = 0


def _assemble(rows: list[dict], *, named: bool = True) -> dict:
    by_developer: dict[str, dict] = {}
    all_models: dict[str, int] = {}
    all_calls: dict[str, int] = {}
    totals = Totals()

    for row in rows:
        person = by_developer.setdefault(
            row["developer_id"],
            {"user_email": row["user_email"], "models": {}, "calls": {}, "totals": Totals()},
        )
        person["models"][row["model"]] = (
            person["models"].get(row["model"], 0) + row["cost_usd_micros"]
        )
        person["calls"][row["model"]] = person["calls"].get(row["model"], 0) + row["requests"]
        all_models[row["model"]] = all_models.get(row["model"], 0) + row["cost_usd_micros"]
        all_calls[row["model"]] = all_calls.get(row["model"], 0) + row["requests"]

        for target in ("person", "all"):
            current = person["totals"] if target == "person" else totals
            merged = Totals(
                billed=current.billed + row["cost_metered_micros"],
                seat=current.seat + row["cost_seat_micros"],
                input=current.input + row["input_tokens"],
                output=current.output + row["output_tokens"],
                cache_read=current.cache_read + row["cache_read_tokens"],
                # uniq per (developer, model), so this over-counts a session
                # that used two models. Named `session_rows` rather than
                # `sessions` downstream so nobody reads it as a distinct count.
                sessions=current.sessions + row["sessions"],
                requests=current.requests + row["requests"],
            )
            if target == "person":
                person["totals"] = merged
            else:
                totals = merged

    contributors = sorted(
        (
            {
                "developer_id": developer_id,
                "user_email": person["user_email"],
                "models": significant_models(person["models"], person["calls"]),
                "requests": person["totals"].requests,
                "billed_cost": Metric(
                    person["totals"].billed, "usd_micros", estimated=True
                ).as_dict(),
                "seat_covered_cost": Metric(
                    person["totals"].seat, "usd_micros", estimated=True
                ).as_dict(),
                "tokens": Metric(
                    person["totals"].input + person["totals"].output + person["totals"].cache_read,
                    "tokens",
                ).as_dict(),
                # True when this person's usage was entirely covered by a seat.
                "on_seat": person["totals"].billed == 0 and person["totals"].seat > 0,
            }
            for developer_id, person in by_developer.items()
        ),
        key=lambda row: -(row["billed_cost"]["value"] + row["seat_covered_cost"]["value"]),
    )

    everyone_on_seats = bool(contributors) and all(row["on_seat"] for row in contributors)

    # Under a team-only policy the rows arrived with no identity to publish --
    # the group is keyed by model and the developer columns are constants -- so
    # there is one anonymous "contributor" carrying the totals. Publishing it
    # would be a row of nobody's work, so the list is dropped and the reason is
    # stated instead of leaving the caller to read an empty list as "no one".
    if not named:
        return {
            "contributors": [],
            "contributors_suppressed": True,
            "contributors_reason": "individual_reporting_disabled",
            **_subject_totals(totals, all_models, all_calls, everyone_on_seats=False),
        }

    return {
        "contributors": contributors,
        **_subject_totals(totals, all_models, all_calls, everyone_on_seats=everyone_on_seats),
    }


def _subject_totals(totals, all_models, all_calls, *, everyone_on_seats: bool) -> dict:
    """The subject's own figures, independent of who is named beneath them.

    Shared by both branches so a team-only response cannot drift into reporting
    different arithmetic from an individual one for the same repository.
    """
    return {
        "models": significant_models(all_models, all_calls),
        "billed_cost": Metric(totals.billed, "usd_micros", estimated=True).as_dict(),
        # What the same work would have cost at API rates. This is the saving
        # when everyone is on a seat, and it is why the figure is kept rather
        # than collapsed into zero.
        "seat_covered_cost": Metric(totals.seat, "usd_micros", estimated=True).as_dict(),
        "everyone_on_seats": everyone_on_seats,
        "tokens": {
            "total": Metric(totals.input + totals.output + totals.cache_read, "tokens").as_dict(),
            "input": Metric(totals.input, "tokens").as_dict(),
            "output": Metric(totals.output, "tokens").as_dict(),
            "cache_read": Metric(totals.cache_read, "tokens").as_dict(),
        },
        "requests": totals.requests,
    }


def repository_detail(window: Window, scope: Scope, repo_key: str) -> dict:
    named = scope.individuals_allowed
    if scope.unresolved_team_lead:
        # Same reasoning as developer_summary/repository_summary: an unassigned
        # team_lead must not fall through to an org-wide answer.
        return {"repo_key": repo_key, "pr_number": None, **_assemble([], named=False)}
    if not scope.repo_visible(repo_key):
        return {"repo_key": repo_key, "pr_number": None, **_assemble([], named=False)}

    params = {
        "start": window.start,
        "end": window.end,
        "repo_key": repo_key,
    }
    if not named:
        params["min_group"] = scope.min_group
        sql = _REPO_DETAIL_TEAM_ONLY
    elif scope.team_id:
        params["team_id"] = scope.team_id
        sql = _REPO_DETAIL_FOR_TEAM
    else:
        sql = _REPO_DETAIL

    rows = TenantQuery(window.tenant_id).run(sql, params)
    payload = {"repo_key": repo_key, "pr_number": None, **_assemble(rows, named=named)}
    attach_avatars(window.tenant_id, payload["contributors"])
    return payload


def pull_request_detail(window: Window, scope: Scope, repo_key: str, pr_number: int) -> dict:
    named = scope.individuals_allowed
    if scope.unresolved_team_lead:
        return {"repo_key": repo_key, "pr_number": pr_number, **_assemble([], named=False)}

    params = {
        "start": window.start,
        "end": window.end,
        "repo_key": repo_key,
        "pr_number": pr_number,
    }
    if not named:
        params["min_group"] = scope.min_group
        sql = _PR_DETAIL_TEAM_ONLY
    elif scope.team_id:
        params["team_id"] = scope.team_id
        sql = _PR_DETAIL_FOR_TEAM
    else:
        sql = _PR_DETAIL

    rows = TenantQuery(window.tenant_id).run(sql, params)
    payload = {"repo_key": repo_key, "pr_number": pr_number, **_assemble(rows, named=named)}
    attach_avatars(window.tenant_id, payload["contributors"])
    return payload


def ai_line_share(
    scope: Scope, tenant_id: str, repo_key: str, pr_number: int | None = None
) -> dict:
    """Lines an agent had a hand in, against lines changed since we started.

    Takes `scope` for the same reason `repository_detail` does: this is
    queried straight from Postgres by `tenant_id` and `repo_key` alone, with
    no suppression of its own, so a caller who was refused the cost detail
    for a hidden local repository must not be able to learn its AI-line
    share here instead -- the repo_key is only a commit hash, not a secret,
    so this has to refuse independently rather than trust the caller only
    ever reaches here after a check upstream.

    Three things this deliberately is and is not:

    It is lines, not files. A share of files answers a different question from a
    share of code and a reader will assume the second.

    It is per file within a commit, not per commit and not per pull request. A
    commit made while an agent was running is not automatically the agent's
    work, and one assisted line must not turn a whole pull request into "AI
    written". Only the files the agent actually edited count.

    It starts when we started. A repository has years of history we never saw,
    and counting it as human-written would report a flattering 2% that is really
    "we were not here". `since` is the first commit we observed, and the
    denominator is only what changed after it -- so a new project honestly
    begins at zero known either way, and grows from measurement rather than from
    assumption.
    """
    from ingest.models import SessionCommit
    from vcs.models import PullRequest, SessionPRLink

    if not scope.repo_visible(repo_key):
        return _empty_share()

    commits = SessionCommit.objects.filter(tenant_id=tenant_id, repo_key=repo_key)

    if pr_number is not None:
        pull_request = (
            PullRequest.objects.filter(
                tenant_id=tenant_id, repository__repo_key=repo_key, number=pr_number
            )
            .only("pk")
            .first()
        )
        if pull_request is None:
            return _empty_share()
        sessions = SessionPRLink.objects.filter(
            tenant_id=tenant_id, pull_request=pull_request
        ).values_list("session_id", flat=True)
        commits = commits.filter(session_id__in=list(sessions))

    rows = list(commits.values("sha", "lines_ai_assisted", "lines_other", "observed_at"))
    if not rows:
        return _empty_share()

    # One row per commit: two sessions open on the same repository both observe
    # the same commit, and counting it twice would inflate both halves.
    seen: dict[str, dict] = {}
    for row in rows:
        seen.setdefault(row["sha"], row)

    ai = sum(row["lines_ai_assisted"] for row in seen.values())
    other = sum(row["lines_other"] for row in seen.values())
    total = ai + other

    return {
        "ai_assisted_lines": ai,
        "other_lines": other,
        "total_lines": total,
        "share": (ai / total) if total else None,
        "commits": len(seen),
        "since": min(row["observed_at"] for row in seen.values()),
        # A file the agent touched and a human then edited counts as assisted,
        # so this leans towards over-reporting AI.
        "approximate": True,
    }


def _empty_share() -> dict:
    return {
        "ai_assisted_lines": 0,
        "other_lines": 0,
        "total_lines": 0,
        "share": None,
        "commits": 0,
        "since": None,
        "approximate": True,
    }


def ai_file_share(
    scope: Scope, tenant_id: str, repo_key: str, pr_number: int | None = None
) -> dict:
    """How much of the change an agent had a hand in.

    Deliberately files, not lines. We never collect code content, and Claude
    Code emits no lines-of-code signal on the telemetry path -- only the Admin
    API reports lines, and only per developer per day, which cannot be placed on
    a pull request. So the honest measure available is how many of the files an
    agent edited, against how many the pull request changed.

    It is a floor and it is approximate in both directions: an agent may touch a
    file that never reaches the diff, and a human may edit a file the agent also
    touched. Reported as `approximate` so the UI can say so rather than printing
    a percentage that looks surveyed.

    Takes `scope` for the same reason `ai_line_share` does -- see its
    docstring.
    """
    from ingest.models import SessionFileTouch
    from vcs.models import PullRequest, SessionPRLink

    if not scope.repo_visible(repo_key):
        return {"touched_files": 0, "changed_files": None, "share": None, "approximate": True}

    touched = SessionFileTouch.objects.filter(tenant_id=tenant_id, repo_key=repo_key)
    changed: int | None = None

    if pr_number is not None:
        pull_request = (
            PullRequest.objects.filter(
                tenant_id=tenant_id, repository__repo_key=repo_key, number=pr_number
            )
            .only("changed_files")
            .first()
        )
        if pull_request is None:
            return {"touched_files": 0, "changed_files": None, "share": None, "approximate": True}
        changed = pull_request.changed_files or None
        sessions = SessionPRLink.objects.filter(
            tenant_id=tenant_id, pull_request=pull_request
        ).values_list("session_id", flat=True)
        touched = touched.filter(session_id__in=list(sessions))

    touched_files = touched.values("path").distinct().count()
    share = None
    if changed:
        # Capped at 1.0: an agent that touched more files than the diff kept is
        # still 100% involved, not 140%.
        share = min(1.0, touched_files / changed)

    return {
        "touched_files": touched_files,
        "changed_files": changed,
        "share": share,
        "approximate": True,
    }
