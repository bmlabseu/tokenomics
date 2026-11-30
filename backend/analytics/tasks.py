"""Attribution rollups.

`v_request_attributed` is an ASOF join plus a range join over two FINAL
subqueries. Acceptable once an hour, a cliff under a dashboard refresh -- so the
PR, repo and coverage grains are flattened here rather than in a materialised
view, which could not see them anyway: they only exist after attribution.

The three rollups that read `fact_api_request` directly (developer, team,
agent) use `FROM {db}.fact_api_request FINAL` rather than the plain table.
Migration 0025 made that table a ReplacingMergeTree keyed on
`(tenant_id, toDate(ts), session_id, ts, request_uid)`; without `FINAL`, a
replayed OTLP batch would insert a second copy of the same request and this
DELETE-then-INSERT job would sum it twice into an AggregatingMergeTree state
that never un-sums. `v_request_attributed`'s own GROUP BY already absorbs a
replay for the four rollups above it, so they need no such change.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from analytics.ch import write_client

logger = logging.getLogger(__name__)

# Sessions arrive late from laptops that were asleep and links are recomputed
# after every PR webhook, so a day is not final when it closes.
LOOKBACK_DAYS = 3

_PR_DAILY = """
INSERT INTO {db}.agg_pr_daily
SELECT
    tenant_id,
    toDate(ts)                                      AS day,
    pr_number,
    repo_key,
    any(branch),
    uniqState(session_id),
    uniqState(if(developer_id != '', developer_id, user_email)),
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(if(attribution = 'commit_exact', cost_usd_derived_micros, toUInt64(0))),
    sumState(if(attribution = 'branch_inferred', cost_usd_derived_micros, toUInt64(0))),
    sumState(if(attribution = 'file_weak', cost_usd_derived_micros, toUInt64(0))),
    sumState(input_tokens),
    sumState(output_tokens),
    min(ts),
    max(ts)
FROM {db}.v_request_attributed(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  AND pr_number != 0
GROUP BY tenant_id, day, pr_number, repo_key
"""

_REPO_DAILY = """
INSERT INTO {db}.agg_repo_daily
SELECT
    tenant_id,
    toDate(ts)                                      AS day,
    repo_key,
    uniqState(session_id),
    uniqState(if(developer_id != '', developer_id, user_email)),
    uniqIfState(pr_number, pr_number != 0),
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(input_tokens),
    sumState(output_tokens)
FROM {db}.v_request_attributed(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  AND repo_key != ''
GROUP BY tenant_id, day, repo_key
"""

# The four buckets partition the total: every request lands in exactly one, so
# exact + strong + weak + unattributed == cost_usd_derived_micros.
_COVERAGE_DAILY = """
INSERT INTO {db}.agg_coverage_daily
SELECT
    tenant_id,
    toDate(ts)                                      AS day,
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(if(attribution = 'commit_exact', cost_usd_derived_micros, toUInt64(0))),
    sumState(if(attribution = 'branch_inferred', cost_usd_derived_micros, toUInt64(0))),
    sumState(if(attribution = 'file_weak', cost_usd_derived_micros, toUInt64(0))),
    sumState(if(attribution IN ('repo_only', 'unattributed'),
               cost_usd_derived_micros, toUInt64(0)))
FROM {db}.v_request_attributed(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
GROUP BY tenant_id, day
"""

# Spend per repository, branch and developer, with or without a pull request.
# Most agent work never reaches one, and a page that only counts PR-linked spend
# reports a fraction of what a team actually did.
_REPO_DEVELOPER_DAILY = """
INSERT INTO {db}.agg_repo_developer_daily
SELECT
    tenant_id,
    toDate(ts)                                      AS day,
    repo_key,
    branch,
    if(developer_id != '', developer_id, user_email) AS developer_id,
    any(user_email),
    model,
    uniqState(session_id),
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(input_tokens),
    sumState(output_tokens),
    sumState(cache_read_tokens),
    uniqIfState(pr_number, pr_number != 0),
    sumState(if(billing_mode = 'subscription', toUInt64(0), cost_usd_derived_micros)),
    sumState(if(billing_mode = 'subscription', cost_usd_derived_micros, toUInt64(0)))
FROM {db}.v_request_attributed(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  AND repo_key != ''
GROUP BY tenant_id, day, repo_key, branch, developer_id, model
"""

# Per pull request, per developer, per model -- the detail a PR page needs.
# `pr_number != 0` is the filter that makes this a PR rollup rather than a copy
# of the repository one: only work a link actually placed on a pull request.
_PR_DEVELOPER_DAILY = """
INSERT INTO {db}.agg_pr_developer_daily
SELECT
    tenant_id,
    toDate(ts)                                      AS day,
    repo_key,
    pr_number,
    branch,
    if(developer_id != '', developer_id, user_email) AS developer_id,
    any(user_email),
    model,
    uniqState(session_id),
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(if(billing_mode = 'subscription', toUInt64(0), cost_usd_derived_micros)),
    sumState(if(billing_mode = 'subscription', cost_usd_derived_micros, toUInt64(0))),
    sumState(input_tokens),
    sumState(output_tokens),
    sumState(cache_read_tokens)
FROM {db}.v_request_attributed(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  AND pr_number != 0
GROUP BY tenant_id, day, repo_key, pr_number, branch, developer_id, model
"""


# The three rollups that used to be fed by a materialised view on
# `fact_api_request`, moved here.
#
# They were the second hop of a two-hop chain -- metric_raw -> mv_metric_fact ->
# fact_api_request -> mv_developer_daily -- and the second hop did not fire, so
# they froze at whatever the last manual rebuild left behind while the facts
# beneath them kept growing. Measured before the change: 4,105 facts for the day
# against 1,500 in the rollup, widening every minute, on a page that reads only
# rollups. Nothing errored, and every historical day reconciled exactly, because
# those days had been repaired by hand.
#
# Producing every rollup one way removes the class rather than this instance:
# there is now no table whose freshness depends on MV chaining semantics.
_DEVELOPER_DAILY = """
INSERT INTO {db}.agg_developer_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    developer_id,
    user_email,
    team_id,
    model,
    tool,
    -- One request, one count. The metric path emits a row per token type, so
    -- counting fact rows made every request figure four or five times too high
    -- and every cost-per-request derived from it correspondingly too low.
    -- Migration 0018 stamps context_source='metric' so the two origins can be
    -- told apart; a metric-only install reports zero requests, which is what
    -- migration 0013 chose for the same reason -- a metric is a delta over an
    -- export interval, not a request, and an honest zero beats a five-fold
    -- overstatement presented as fact.
    countStateIf(toUInt64(1), context_source != 'metric'),
    sumState(if(billing_mode = 'subscription', toUInt64(0), cost_usd_derived_micros)),
    sumState(cost_usd_vendor_micros),
    sumState(input_tokens),
    sumState(output_tokens),
    sumState(cache_read_tokens),
    sumState(tokens_reasoning),
    uniqState(session_id),
    sumState(if(billing_mode = 'subscription', cost_usd_derived_micros, toUInt64(0))),
    sumState(if(billing_mode = '', cost_usd_derived_micros, toUInt64(0)))
FROM {db}.v_fact_billable(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  -- An agent has no developer, and person-side suppression must not have to
  -- reason about a subject it was never built for. Keeping agent rows out of
  -- this rollup at the source is what makes "agent rows never appear in
  -- developer_summary" a property of the data, not a hope about every
  -- caller's WHERE clause (docs/subject-model.md).
  AND subject_type = 'person'
GROUP BY tenant_id, day, developer_id, user_email, team_id, model, tool
"""

_TEAM_DAILY = """
INSERT INTO {db}.agg_team_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    team_id,
    model,
    tool,
    uniqState(if(developer_id != '', developer_id, user_email)),
    -- One request, one count. The metric path emits a row per token type, so
    -- counting fact rows made every request figure four or five times too high
    -- and every cost-per-request derived from it correspondingly too low.
    -- Migration 0018 stamps context_source='metric' so the two origins can be
    -- told apart; a metric-only install reports zero requests, which is what
    -- migration 0013 chose for the same reason -- a metric is a delta over an
    -- export interval, not a request, and an honest zero beats a five-fold
    -- overstatement presented as fact.
    countStateIf(toUInt64(1), context_source != 'metric'),
    uniqState(session_id),
    sumState(if(billing_mode = 'subscription', toUInt64(0), cost_usd_derived_micros)),
    sumState(input_tokens),
    sumState(output_tokens),
    sumState(if(billing_mode = 'subscription', cost_usd_derived_micros, toUInt64(0))),
    sumState(if(billing_mode = '', cost_usd_derived_micros, toUInt64(0))),
    -- Migration 0026: per-token-type sharing coefficients need per-type
    -- counts, not just input/output. See analytics.queries._cost_by_token_type
    -- for what this does and does not let the sharing engine do honestly.
    sumState(cache_read_tokens),
    sumState(cache_creation_tokens)
FROM {db}.v_fact_billable(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  AND subject_type = 'person'
GROUP BY tenant_id, day, team_id, model, tool
"""

# The agent-subject rollup. No `min_group_size`-shaped filter anywhere in this
# query or its reader (`analytics.agents.agent_summary`) -- docs/subject-model.md
# is explicit that suppression is a person-side control only, and a service
# name is declared, not inferred, so there is no confidence ladder to floor.
_AGENT_DAILY = """
INSERT INTO {db}.agg_agent_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    agent_service,
    agent_environment,
    owning_team,
    model,
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(cost_usd_vendor_micros),
    sumState(input_tokens),
    sumState(output_tokens),
    uniqState(customer)
FROM {db}.v_fact_billable(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  AND subject_type = 'agent'
GROUP BY tenant_id, day, agent_service, agent_environment, owning_team, model
"""

# The agent-side counterpart to `_REPO_DEVELOPER_DAILY`: spend by repository
# and pull request for the agent subject, not the person one. No `branch`,
# `developer_id` or k-anonymity floor -- an agent request carries none of the
# first two (0024) and the third is a person-side control only
# (docs/subject-model.md). `repo_key`/`pr_number` are declared, stamped only
# by `connectors.agent_spend` (clickhouse/migrations/0027's header); this
# query does not filter `repo_key != ''` the way `_REPO_DEVELOPER_DAILY`
# does, because an agent row with no declared repo is the honest
# `__unallocated__` state `analytics.queries.spend_flow` renders as a row, not
# something to drop before it ever reaches the rollup.
_AGENT_REPO_DAILY = """
INSERT INTO {db}.agg_agent_repo_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    agent_service,
    repo_key,
    pr_number,
    model,
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(input_tokens),
    sumState(output_tokens)
FROM {db}.v_fact_billable(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
  AND subject_type = 'agent'
GROUP BY tenant_id, day, agent_service, repo_key, pr_number, model
"""

_TOOL_DAILY = """
INSERT INTO {db}.agg_tool_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    tool,
    tool_name,
    source,
    sumState(toUInt64(decision = 'accept')),
    sumState(toUInt64(decision = 'reject')),
    countState(toUInt64(1)),
    uniqState(session_id)
FROM {db}.fact_tool_decision
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{start:Date}} AND {{end:Date}}
GROUP BY tenant_id, day, tool, tool_name, source
"""

TABLES = {
    "agg_pr_daily": _PR_DAILY,
    "agg_repo_daily": _REPO_DAILY,
    "agg_repo_developer_daily": _REPO_DEVELOPER_DAILY,
    "agg_pr_developer_daily": _PR_DEVELOPER_DAILY,
    "agg_coverage_daily": _COVERAGE_DAILY,
    "agg_developer_daily": _DEVELOPER_DAILY,
    "agg_team_daily": _TEAM_DAILY,
    "agg_tool_daily": _TOOL_DAILY,
    "agg_agent_daily": _AGENT_DAILY,
    "agg_agent_repo_daily": _AGENT_REPO_DAILY,
}


def rebuild(ch, tenant_id: str, start: date, end: date, database: str | None = None) -> None:
    """Recompute one tenant's flattened rollups for a closed day range.

    Delete-then-insert rather than append: the task re-runs over a trailing
    window, and AggregatingMergeTree would sum the reruns together. Between
    the DELETE and the matching INSERT for a given table, a dashboard reading
    that table sees an empty window rather than the numbers it had a moment
    ago -- not a corruption, but a real, if usually brief, gap.

    Not `ALTER TABLE ... REPLACE PARTITION`, even though that would make the
    swap atomic: every one of these tables partitions by `toYYYYMM(day)`
    alone, with no tenant in the partition expression, so one partition holds
    every tenant's rows for that month. Replacing a partition to refresh one
    tenant's `LOOKBACK_DAYS`-day window would mean first copying every other
    tenant's rows for that same month into a scratch table, on every tenant's
    hourly rebuild -- turning an O(window) job into an O(fleet) one paid
    repeatedly by every tenant in it, to buy atomicity for a gap that is
    already bounded to a handful of tables' worth of DELETE+INSERT pairs, not
    a data-loss risk. `rollup_pr_daily` instead takes a per-tenant Redis lock
    (`blocking_timeout=0`) around this whole call, which is what the gap
    actually needed protection from: two overlapping rebuilds for the same
    tenant interleaving their DELETEs and INSERTs and leaving the tables
    mid-window with neither run's data, or double-counting the window
    permanently if one run's INSERT lands after the other run's DELETE of the
    same rows. A lock cannot make the visible gap disappear, but it does make
    the gap the only symptom, ever -- never a wrong number that stays wrong.
    """
    # See rollup_pr_daily's comment below for why a literal default here is
    # the wrong fix even though every current caller already resolves before
    # calling in: the SQL formats the database name into the query text
    # itself, so this has to be a real value on its own too.
    database = database or settings.CLICKHOUSE_DATABASE
    params = {"tenant_id": str(tenant_id), "start": start, "end": end}
    for table, insert in TABLES.items():
        ch.command(
            f"DELETE FROM {database}.{table} "  # noqa: S608 -- both names are ours
            "WHERE tenant_id = {tenant_id:String} AND day BETWEEN {start:Date} AND {end:Date}",
            parameters=params,
        )
        ch.command(insert.format(db=database), parameters=params)


def _rebuild_lock(tenant_id: str):
    import redis

    # `blocking_timeout=0`: an overlapping run (a manual trigger while beat's
    # own hourly one is still mid-flight, or two beat workers on a
    # misconfigured deployment) skips this tenant this cycle rather than
    # queuing up behind the one already running -- the next scheduled tick
    # covers the same window again regardless. `timeout` bounds a crashed
    # holder to one rebuild cycle's worth of staleness.
    client = redis.from_url(settings.REDIS_URL)
    return client.lock(f"rollup:rebuild:{tenant_id}", timeout=600, blocking_timeout=0)


@shared_task(name="analytics.tasks.rollup_pr_daily")
def rollup_pr_daily(days: int = LOOKBACK_DAYS, database: str | None = None) -> int:
    from django.conf import settings

    from tenants.models import Tenant

    end = timezone.now().date()
    start = end - timedelta(days=days)
    # Resolved once, to a real value, rather than left as None and passed
    # through: write_client(database=None) falls back to settings on its own,
    # but rebuild()'s SQL templates format {db} into the query text itself, so
    # a client connected to one database with a query that still names a
    # different one targets whichever name the SQL says, not wherever the
    # client actually points. A default of "tokenomics" here once silently coincided
    # with settings in every deployment that had ever been tested, and stopped
    # coinciding the moment a deployment did not -- the same shape of bug
    # already found in otlp_writer for the same reason.
    resolved = database or settings.CLICKHOUSE_DATABASE
    ch = write_client(database=resolved)

    processed = 0
    for tenant_id in Tenant.objects.values_list("pk", flat=True):
        lock = _rebuild_lock(str(tenant_id))
        if not lock.acquire(blocking=False):
            logger.info("Skipping rollup rebuild for tenant %s: already running", tenant_id)
            continue
        try:
            rebuild(ch, str(tenant_id), start, end, database=resolved)
        except Exception:
            # One tenant's bad data must not stop the rest of the fleet's
            # dashboards from updating.
            logger.exception("PR rollup failed", extra={"tenant_id": tenant_id})
            continue
        finally:
            try:
                lock.release()
            except Exception:  # noqa: S110 -- see analytics.guard's _ConcurrencySlot
                # Already expired or already released; nothing left to free,
                # and raising here would bury whatever exception, if any,
                # is already propagating from the try block above.
                pass
        processed += 1
    return processed


@shared_task(name="analytics.tasks.reconcile_smoke")
def reconcile_smoke(day: str | None = None) -> list[dict]:
    """Nightly sum-of-parts check; returns the drift it found.

    Raises rather than returning a success code on drift, so a broken rollup
    chain surfaces as a task failure in the beat log instead of a page nobody
    reads. The management command `reconcile_smoke` shells this same body for a
    human to run against a specific day.
    """
    from analytics.management.commands.reconcile_smoke import Command

    command = Command()
    target = date.fromisoformat(day) if day else timezone.localdate() - timedelta(days=1)
    found = command._check_day(target)
    if found:
        rows = [dict(zip(("tenant", "table", "fact", "rollup"), row, strict=True)) for row in found]
        logger.error("Reconciliation drift", extra={"drift": rows})
        raise RuntimeError(f"{len(found)} tenant rollup(s) drifted from their facts on {target}")
    return found
