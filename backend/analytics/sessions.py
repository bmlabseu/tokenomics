"""Per-session stats-strip panels: turns, steps, LLM/tool timing, tokens, context.

The two tables this reads (`agg_session_step`, `agg_session_tool_call` --
migration 0022) exist because a session can span more than one writer replica:
several processes consume one Redis stream, and no single one of them ever
sees a whole session end to end. Folding a session's timeline into one answer
therefore has to happen in ClickHouse, at read time, by merging whatever
partial state each replica emitted -- which is exactly what `-Merge` on an
`AggregateFunction` state does, in any insertion order.

Access control for this panel -- who may look at a given session -- is a
role/self-access decision made at the view layer, decided later. `session_panel`
answers "what happened in this session" for a tenant already known to be
allowed to ask, so `suppressed` is always False here: there is no group-size
floor to apply to a single session the way there is to a developer or team
rollup.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from analytics.guard import TenantQuery
from analytics.queries import Metric

_EPOCH = datetime(1970, 1, 1)

_TOKEN_KEYS = ("uncached_input", "cache_read", "cache_write", "output", "reasoning")


# `-Merge` on a state nothing ever updated returns the type's default, not
# NULL -- for DateTime64 that is the epoch. A real event can never land there,
# so it is the only safe "this did not happen" marker available from SQL.
def _present(value: datetime | None) -> bool:
    return value is not None and value > _EPOCH


def _ms(later: datetime, earlier: datetime) -> int:
    return max(0, round((later - earlier).total_seconds() * 1000))


_STEP_SQL = """
SELECT
    tool,
    turn,
    step,
    minMerge(step_start_ts)         AS step_start_ts,
    maxMerge(step_end_ts)           AS step_end_ts,
    minMerge(first_token_ts)        AS first_token_ts,
    maxMerge(request_ts)            AS request_ts,
    countMerge(requests)            AS requests,
    sumMerge(duration_ms)           AS duration_ms,
    sumMerge(input_tokens)          AS input_tokens,
    sumMerge(output_tokens)         AS output_tokens,
    sumMerge(cache_read_tokens)     AS cache_read_tokens,
    sumMerge(cache_creation_tokens) AS cache_creation_tokens,
    sumMerge(reasoning_tokens)      AS reasoning_tokens,
    anyLastMerge(model)             AS model,
    anyLastMerge(provider)          AS provider,
    anyLastMerge(context_window)    AS context_window,
    maxMerge(interrupted)           AS interrupted,
    minMerge(first_ts)              AS first_ts,
    maxMerge(last_ts)               AS last_ts
FROM agg_session_step
WHERE tenant_id = {tenant_id:String} AND session_id = {session_id:String}
GROUP BY tool, turn, step
ORDER BY turn, step
"""

_TOOL_CALL_SQL = """
SELECT
    call_id,
    minMerge(call_ts)            AS call_ts,
    minMerge(result_ts)          AS result_ts,
    anyMerge(tool_name)          AS tool_name,
    anyMerge(turn)               AS turn,
    anyMerge(step)               AS step,
    anyLastMerge(success)        AS success,
    sumMerge(vendor_duration_ms) AS vendor_duration_ms
FROM agg_session_tool_call
WHERE tenant_id = {tenant_id:String} AND session_id = {session_id:String}
GROUP BY call_id
"""

# The flat-session fallback. A Claude Code/Codex session never carries turn or
# step, so agg_session_step collapses it to one (0, 0) row -- fine for the
# totals, useless for a per-request timeline. fact_api_request already has one
# row per request, typed, so that is what the timeline reads instead.
#
# `FINAL`: fact_api_request is a ReplacingMergeTree keyed on request_uid
# (migration 0025) precisely so a replayed batch does not double a request in
# a per-session timeline or its totals -- the same reasoning `reconcile_smoke`
# and `analytics.tasks.rebuild` apply to their own direct reads of this table.
_FLAT_REQUEST_SQL = """
SELECT
    ts,
    model,
    input_tokens,
    output_tokens,
    cache_read_tokens,
    cache_creation_tokens,
    tokens_reasoning,
    duration_ms
FROM v_fact_billable(tenant_id = {tenant_id:String})
WHERE tenant_id = {tenant_id:String} AND session_id = {session_id:String}
ORDER BY ts
"""

# Claude Code's tool_result can carry no id at all, so no row for it ever
# reaches agg_session_tool_call (see migration 0022's comment). Its duration
# is not lost -- it is on the fact row the CLI reported it on.
_TOOL_RESULT_FALLBACK_SQL = """
SELECT tool_name, duration_ms, success
FROM fact_tool_result
WHERE tenant_id = {tenant_id:String} AND session_id = {session_id:String}
ORDER BY ts
"""


def _tokens_envelope(totals: dict[str, int]) -> dict[str, Any]:
    return {key: Metric(totals[key], "tokens").as_dict() for key in _TOKEN_KEYS}


def _tool_time(
    query: TenantQuery, session_id: str
) -> tuple[int, dict[tuple[int, int], list[dict]]]:
    """Tool time and, where derivable, which (turn, step) each call belongs to."""
    call_rows = query.run(_TOOL_CALL_SQL, {"session_id": session_id})
    if not call_rows:
        fallback = query.run(_TOOL_RESULT_FALLBACK_SQL, {"session_id": session_id})
        return sum(int(row["duration_ms"]) for row in fallback), {}

    by_step: dict[tuple[int, int], list[dict]] = {}
    total = 0
    for row in call_rows:
        if _present(row["call_ts"]) and _present(row["result_ts"]):
            call_ms = _ms(row["result_ts"], row["call_ts"])
        else:
            call_ms = int(row["vendor_duration_ms"])
        total += call_ms
        key = (int(row["turn"]), int(row["step"]))
        by_step.setdefault(key, []).append(
            {
                "name": row["tool_name"],
                "tool_ms": call_ms,
                "success": bool(row["success"]),
            }
        )
    return total, by_step


def _flat_panel(query: TenantQuery, session_id: str, tool: str, tool_ms: int) -> dict[str, Any]:
    requests = query.run(_FLAT_REQUEST_SQL, {"session_id": session_id})

    totals = dict.fromkeys(_TOKEN_KEYS, 0)
    models: list[str] = []
    timeline: list[dict[str, Any]] = []
    llm_ms = 0

    for row in requests:
        llm_ms += int(row["duration_ms"])
        row_tokens = {
            "uncached_input": int(row["input_tokens"]),
            "cache_read": int(row["cache_read_tokens"]),
            "cache_write": int(row["cache_creation_tokens"]),
            "output": int(row["output_tokens"]),
            "reasoning": int(row["tokens_reasoning"]),
        }
        for key, value in row_tokens.items():
            totals[key] += value
        if row["model"] and row["model"] not in models:
            models.append(row["model"])
        timeline.append(
            {
                "turn": 0,
                "step": 0,
                "model": row["model"],
                # fact_api_request carries no provider column (CLAUDE.md scope:
                # only the ClickHouse layer changes here), so a flat-mode entry
                # cannot report one.
                "provider": "",
                "llm_ms": int(row["duration_ms"]),
                "tool_calls": [],
                "tokens": row_tokens,
                "ts": row["ts"].isoformat(),
            }
        )

    return {
        "tool": tool,
        "models": models,
        "started_at": requests[0]["ts"].isoformat() if requests else None,
        "ended_at": requests[-1]["ts"].isoformat() if requests else None,
        "turns": Metric(0, "count").as_dict(),
        "steps": Metric(0, "count").as_dict(),
        "requests": Metric(len(requests), "count").as_dict(),
        # duration_ms is Claude Code/Codex's own exact figure, never a
        # timestamp difference, so this is never estimated.
        "llm_ms": Metric(llm_ms, "ms").as_dict(),
        "tool_ms": Metric(tool_ms, "ms").as_dict(),
        "tokens": _tokens_envelope(totals),
        "timeline": timeline,
    }


def _structured_panel(
    step_rows: list[dict],
    structured: list[dict],
    tool: str,
    tool_ms: int,
    tool_calls_by_step: dict[tuple[int, int], list[dict]],
) -> dict[str, Any]:
    totals = dict.fromkeys(_TOKEN_KEYS, 0)
    models: list[str] = []
    timeline: list[dict[str, Any]] = []

    llm_ms_total = 0
    llm_estimated = False
    ttft_total = 0
    ttft_seen = False
    decode_total = 0
    decode_seen = False
    last_request_row: dict | None = None

    for row in structured:
        row_tokens = {
            "uncached_input": int(row["input_tokens"]),
            "cache_read": int(row["cache_read_tokens"]),
            "cache_write": int(row["cache_creation_tokens"]),
            "output": int(row["output_tokens"]),
            "reasoning": int(row["reasoning_tokens"]),
        }
        for key, value in row_tokens.items():
            totals[key] += value
        if row["model"] and row["model"] not in models:
            models.append(row["model"])

        step_llm_ms = 0
        if int(row["requests"]) > 0:
            if _present(row["step_start_ts"]) and _present(row["request_ts"]):
                # No exact figure for this step (dsh/reasonix report neither
                # duration_ms nor a server-side span), so the boundary events
                # themselves are the only measurement available.
                step_llm_ms = _ms(row["request_ts"], row["step_start_ts"])
                llm_estimated = True
            else:
                step_llm_ms = int(row["duration_ms"])
            llm_ms_total += step_llm_ms
            last_request_row = row

        step_ttft_ms = None
        if _present(row["first_token_ts"]) and _present(row["step_start_ts"]):
            step_ttft_ms = _ms(row["first_token_ts"], row["step_start_ts"])
            ttft_total += step_ttft_ms
            ttft_seen = True

        if _present(row["request_ts"]) and _present(row["first_token_ts"]):
            decode_total += _ms(row["request_ts"], row["first_token_ts"])
            decode_seen = True

        if _present(row["step_start_ts"]):
            entry_ts = row["step_start_ts"].isoformat()
        elif _present(row["request_ts"]):
            entry_ts = row["request_ts"].isoformat()
        else:
            entry_ts = None

        entry: dict[str, Any] = {
            "turn": int(row["turn"]),
            "step": int(row["step"]),
            "model": row["model"],
            "provider": row["provider"],
            "llm_ms": step_llm_ms,
            "tool_calls": tool_calls_by_step.get((int(row["turn"]), int(row["step"])), []),
            "tokens": row_tokens,
            "ts": entry_ts,
        }
        if step_ttft_ms is not None:
            entry["ttft_ms"] = step_ttft_ms
        timeline.append(entry)

    context_window = max((int(row["context_window"]) for row in step_rows), default=0)
    context = None
    if context_window:
        pressure = 0
        if last_request_row is not None:
            pressure = (
                int(last_request_row["input_tokens"])
                + int(last_request_row["cache_read_tokens"])
                + int(last_request_row["cache_creation_tokens"])
            )
        context = {
            "window": Metric(context_window, "tokens").as_dict(),
            "pressure_tokens": Metric(pressure, "tokens").as_dict(),
        }

    first_ts = [row["first_ts"] for row in step_rows if _present(row["first_ts"])]
    last_ts = [row["last_ts"] for row in step_rows if _present(row["last_ts"])]

    panel: dict[str, Any] = {
        "tool": tool,
        "models": models,
        "started_at": min(first_ts).isoformat() if first_ts else None,
        "ended_at": max(last_ts).isoformat() if last_ts else None,
        "turns": Metric(len({int(row["turn"]) for row in structured}), "count").as_dict(),
        "steps": Metric(len(structured), "count").as_dict(),
        "requests": Metric(sum(int(row["requests"]) for row in structured), "count").as_dict(),
        "llm_ms": Metric(llm_ms_total, "ms", estimated=llm_estimated).as_dict(),
        "tool_ms": Metric(tool_ms, "ms").as_dict(),
        "tokens": _tokens_envelope(totals),
        "timeline": timeline,
    }
    if ttft_seen:
        panel["ttft_ms"] = Metric(ttft_total, "ms", estimated=True).as_dict()
    if decode_seen:
        panel["decode_ms"] = Metric(decode_total, "ms", estimated=True).as_dict()
    if context is not None:
        panel["context"] = context
    return panel


def session_panel(tenant_id: str, session_id: str) -> dict[str, Any] | None:
    """The stats-strip data for one session, or None if this tenant has none.

    `None` means "no rows for this (tenant, session)", which the view turns
    into a 404 -- never a 403, per CLAUDE.md invariant 3: a foreign tenant's
    session id must not confirm that the session exists at all.
    """
    query = TenantQuery(tenant_id)
    step_rows = query.run(_STEP_SQL, {"session_id": session_id})
    if not step_rows:
        return None

    tool = step_rows[0]["tool"]
    structured = [row for row in step_rows if int(row["turn"]) > 0]

    tool_ms, tool_calls_by_step = _tool_time(query, session_id)

    if not structured:
        # The only key present is (0, 0): this agent does not report turn/step
        # at all, so there is nothing to group a timeline by. See migration
        # 0022's header for why that row still exists rather than being
        # filtered out.
        return _flat_panel(query, session_id, tool, tool_ms)

    return _structured_panel(step_rows, structured, tool, tool_ms, tool_calls_by_step)


def session_list(
    tenant_id: str,
    *,
    developer_id: str | None = None,
    repo_key: str | None = None,
    pr_number: int | None = None,
    since: date,
    until: date,
    limit: int = 50,
) -> list[dict]:
    """One row per session in [since, until], newest-ended first.

    Reads `fact_api_request` directly rather than a daily rollup: a session's
    start/end and per-model mix have to be reconstructed from every request it
    made, and the day-grain aggregates used elsewhere already threw that away.

    Like `session_panel`, this has no notion of who may ask -- a `developer_id`
    filter is applied here exactly as given, with no suppression logic. That
    decision (whose rows a given caller may request) is the view layer's job,
    the same split `session_panel`'s docstring describes for access control.

    `repo_key` is resolved against `session_interval`, the ClickHouse mirror of
    the Postgres table Django writes (see `ingest.tasks.mirror_session_intervals`).
    This only needs "did this session ever touch that repo", not "which repo
    was it on at time t", so a plain `IN` against every interval the session
    ever had is enough -- no ASOF join, unlike `v_request_attributed`, which
    has to place a single *request* on the interval current at that moment.

    `pr_number` is resolved against `session_pr_link` the same way: which
    sessions were ever linked to this PR, not which PR a given request's
    moment falls into (that placement, and the cost split it produces, is
    `v_request_attributed`'s ASOF-joined job, not this list's). `deleted = 0`
    excludes a link Postgres retracted -- migration 0023's tombstone -- so a
    session whose only evidence for this PR was a force-push that moved the
    commit elsewhere stops showing up here the same way it stops billing the
    PR.
    """
    clauses = []
    params: dict[str, Any] = {"since": since, "until": until, "limit": limit}

    if developer_id is not None:
        clauses.append("AND developer_id = {developer_id:String}")
        params["developer_id"] = developer_id

    if repo_key is not None:
        clauses.append(
            "AND session_id IN ("
            "SELECT session_id FROM session_interval FINAL "
            "WHERE tenant_id = {tenant_id:String} AND repo_key = {repo_key:String}"
            ")"
        )
        params["repo_key"] = repo_key

    if pr_number is not None:
        clauses.append(
            "AND session_id IN ("
            "SELECT session_id FROM session_pr_link FINAL "
            "WHERE tenant_id = {tenant_id:String} AND pr_number = {pr_number:UInt32} "
            "AND deleted = 0"
            ")"
        )
        params["pr_number"] = pr_number

    sql = f"""
SELECT
    session_id,
    any(tool)                     AS tool,
    any(developer_id)             AS developer_id,
    min(ts)                       AS started_at,
    max(ts)                       AS ended_at,
    count()                       AS requests,
    groupUniqArray(model)         AS models,
    sum(input_tokens + output_tokens + cache_read_tokens
        + cache_creation_tokens + tokens_reasoning)
                                   AS tokens_total,
    sum(cost_usd_derived_micros)  AS cost_usd_derived_micros
FROM v_fact_billable(tenant_id = {{tenant_id:String}})
WHERE tenant_id = {{tenant_id:String}}
  AND toDate(ts) BETWEEN {{since:Date}} AND {{until:Date}}
  {" ".join(clauses)}
GROUP BY session_id
ORDER BY ended_at DESC
LIMIT {{limit:UInt32}}
"""

    rows = TenantQuery(tenant_id).run(sql, params)
    return [
        {
            "session_id": row["session_id"],
            "tool": row["tool"],
            "developer_id": row["developer_id"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "models": list(row["models"]),
            "requests": Metric(int(row["requests"]), "count").as_dict(),
            "tokens_total": Metric(int(row["tokens_total"]), "tokens").as_dict(),
            "cost_usd_derived_micros": Metric(
                int(row["cost_usd_derived_micros"]), "usd_micros", estimated=True
            ).as_dict(),
        }
        for row in rows
    ]
