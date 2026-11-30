"""Production-agent spend: the agent-subject half of `docs/subject-model.md`.

Deliberately its own module rather than more functions on `analytics.queries`:
every function in `queries.py` takes a `Scope` and applies `min_group_size` /
`individuals_allowed`, because that module is entirely about the person side's
privacy floor. Agent spend has none of that -- "Privacy controls apply to the
person side only" (docs/subject-model.md) -- so importing `Scope` here at all
would invite a caller to pass one and expect it to do something. There is no
`min_group_size` floor anywhere below, and there should never be one: agent
spend is not personal data, and a service with two agents is not a team of two
people.
"""

from __future__ import annotations

from analytics.guard import TenantQuery
from analytics.queries import Metric, Window

# `%(...)s`, not str.format: ClickHouse's own bound-parameter syntax
# (`{tenant_id:String}`) is brace-delimited, and str.format on a string
# containing both would try to substitute those too.
_AGENT_SUMMARY_BASE = """
SELECT
    agent_service,
    agent_environment,
    owning_team,
    model,
    countMerge(requests)                   AS requests,
    sumMerge(cost_usd_derived_micros)      AS cost_usd_micros,
    sumMerge(cost_usd_vendor_micros)       AS cost_usd_vendor_micros,
    sumMerge(input_tokens)                 AS input_tokens,
    sumMerge(output_tokens)                AS output_tokens,
    uniqMerge(customers)                   AS customers
FROM agg_agent_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
%(environment_filter)s
%(team_filter)s
GROUP BY agent_service, agent_environment, owning_team, model
ORDER BY cost_usd_micros DESC
"""


def agent_summary(
    window: Window,
    *,
    environment: str | None = None,
    team: str | None = None,
) -> list[dict]:
    """Spend per service, environment, owning team and model.

    No `limit` and no suppression: an agent's name is declared, not inferred,
    so there is no confidence ladder and no floor to enforce. `identity_coverage`
    -- whether the spend arrived carrying a subject id at all -- is the honest
    quality metric on this side (docs/subject-model.md); `agg_agent_daily` does
    not currently carry it as a column, so a service value of `__unallocated__`
    (the same reserved key OpenCost-style buckets use elsewhere in this
    product) is how a caller reads "measured, no attributing link" today.
    """
    params = {"start": window.start, "end": window.end}
    if environment:
        params["environment"] = environment
    if team:
        params["team"] = team

    sql = _AGENT_SUMMARY_BASE % {
        "environment_filter": (
            "AND agent_environment = {environment:String}" if environment else ""
        ),
        "team_filter": "AND owning_team = {team:String}" if team else "",
    }

    rows = TenantQuery(window.tenant_id).run(sql, params)
    return [
        {
            "agent_service": row["agent_service"],
            "agent_environment": row["agent_environment"],
            "owning_team": row["owning_team"],
            "model": row["model"],
            "requests": row["requests"],
            "cost": Metric(row["cost_usd_micros"], "usd_micros", estimated=True).as_dict(),
            "vendor_cost": Metric(
                row["cost_usd_vendor_micros"], "usd_micros", estimated=False
            ).as_dict(),
            "input_tokens": Metric(row["input_tokens"], "tokens").as_dict(),
            "output_tokens": Metric(row["output_tokens"], "tokens").as_dict(),
            "customers": row["customers"],
        }
        for row in rows
    ]
