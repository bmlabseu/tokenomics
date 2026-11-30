-- Per-session step and tool-call aggregates, for the stats-strip panel.
--
-- Why AggregateFunction states rather than folding a session in the writer:
-- several writer replicas can consume one Redis stream, so no single process
-- ever sees a whole session end to end -- one replica might see a step's
-- start, another its api_request, a third its tool_call. A state written by
-- whichever replica saw whichever event, merged later by ClickHouse itself,
-- is the only way to answer "how long did this step take" without a
-- rendezvous point that does not exist. Same reasoning as agg_developer_daily
-- in 0001, applied to a grain the writer cannot see in one place.
--
-- Why turn=0, step=0 rows are kept rather than filtered: `attributes['turn']`
-- and `attributes['step']` are dsh/reasonix concepts. A Claude Code or Codex
-- session emits `.api_request` with neither, so `toUInt32OrZero` on a missing
-- attribute lands every one of its requests at (0, 0). That is not garbage --
-- it is "this agent does not report turn/step", and `sessions.session_panel`
-- reads it as the flat per-request list dsh's own UI would call a session with
-- one turn and one step. Dropping those rows would mean every Claude Code
-- session panel comes back empty.
--
-- `request_context` (`context_window`) is deliberately not required to carry
-- turn/step: dsh emits it once, not per step, so it is expected to land in the
-- (0, 0) bucket even inside an otherwise fully turn/step-tracked session.
-- `session_panel` reads the window from whichever row in the session carries
-- it, not from the step it happens to key against. Prompt pressure is a
-- different number from the window: it is `input + cache_read +
-- cache_creation` tokens of one request, not the model's context size -- dsh's
-- own `contextPressure` is exactly "how much of the window this turn used",
-- so it is derived per-request downstream rather than stored here.
--
-- Two tables because they have different keys and different lifetimes: a step
-- is (turn, step) and lives as long as the LLM call it wraps; a tool call is
-- (call_id) and can outlive the step if a result arrives late. Joining them at
-- read time by (turn, step) is cheap; joining them here would mean picking one
-- table's grain and losing the other's.

CREATE TABLE IF NOT EXISTS tokenomics.agg_session_step
(
    tenant_id             LowCardinality(String),
    session_id            String,
    tool                  LowCardinality(String),
    turn                  UInt32,
    step                  UInt32,

    -- Boundary timestamps. Absent states merge to the DateTime64 default
    -- (1970-01-01), which `sessions.session_panel` treats as "did not happen"
    -- rather than as a real instant -- these are step-scoped and no session
    -- reaches epoch.
    step_start_ts         AggregateFunction(min, DateTime64(3)),
    step_end_ts           AggregateFunction(max, DateTime64(3)),
    first_token_ts        AggregateFunction(min, DateTime64(3)),
    request_ts            AggregateFunction(max, DateTime64(3)),

    requests              AggregateFunction(count, UInt64),
    -- Exact LLM wall time as Claude Code/Codex report it. dsh/reasonix do not
    -- emit duration_ms, so this stays at its zero state for them and
    -- `session_panel` falls back to step_start_ts/request_ts instead.
    duration_ms           AggregateFunction(sum, UInt32),
    input_tokens          AggregateFunction(sum, UInt64),
    output_tokens         AggregateFunction(sum, UInt64),
    cache_read_tokens     AggregateFunction(sum, UInt64),
    cache_creation_tokens AggregateFunction(sum, UInt64),
    reasoning_tokens      AggregateFunction(sum, UInt64),

    model                 AggregateFunction(anyLast, String),
    provider              AggregateFunction(anyLast, String),
    context_window        AggregateFunction(anyLast, UInt32),
    interrupted           AggregateFunction(max, UInt8),

    developer_id          AggregateFunction(anyLast, String),
    team_id               AggregateFunction(anyLast, String),

    first_ts              AggregateFunction(min, DateTime64(3)),
    last_ts               AggregateFunction(max, DateTime64(3))
)
ENGINE = AggregatingMergeTree
ORDER BY (tenant_id, session_id, tool, turn, step);

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_session_step
TO tokenomics.agg_session_step AS
SELECT
    tenant_id,
    session_id,
    tool,
    toUInt32OrZero(attributes['turn']) AS turn,
    toUInt32OrZero(attributes['step']) AS step,

    minIfState(ts, endsWith(event_name, '.step_start'))    AS step_start_ts,
    maxIfState(ts, endsWith(event_name, '.step_end'))      AS step_end_ts,
    minIfState(ts, endsWith(event_name, '.first_token'))   AS first_token_ts,
    maxIfState(ts, endsWith(event_name, '.api_request'))   AS request_ts,

    countIfState(endsWith(event_name, '.api_request'))     AS requests,
    sumIfState(
        toUInt32(toFloat64OrZero(attributes['duration_ms'])),
        endsWith(event_name, '.api_request')
    )                                                       AS duration_ms,
    sumIfState(
        toUInt64(toFloat64OrZero(attributes['input_tokens'])),
        endsWith(event_name, '.api_request')
    )                                                       AS input_tokens,
    sumIfState(
        toUInt64(toFloat64OrZero(attributes['output_tokens'])),
        endsWith(event_name, '.api_request')
    )                                                       AS output_tokens,
    sumIfState(
        toUInt64(toFloat64OrZero(attributes['cache_read_tokens'])),
        endsWith(event_name, '.api_request')
    )                                                       AS cache_read_tokens,
    sumIfState(
        toUInt64(toFloat64OrZero(attributes['cache_creation_tokens'])),
        endsWith(event_name, '.api_request')
    )                                                       AS cache_creation_tokens,
    sumIfState(
        toUInt64(toFloat64OrZero(attributes['reasoning_tokens'])),
        endsWith(event_name, '.api_request')
    )                                                       AS reasoning_tokens,

    anyLastIfState(attributes['model'], endsWith(event_name, '.api_request'))    AS model,
    anyLastIfState(attributes['provider'], endsWith(event_name, '.api_request')) AS provider,
    anyLastIfState(
        toUInt32OrZero(attributes['context_window']),
        endsWith(event_name, '.request_context')
    )                                                       AS context_window,
    maxIfState(
        attributes['interrupted'] = 'true',
        endsWith(event_name, '.api_request')
    )                                                       AS interrupted,

    anyLastState(developer_id) AS developer_id,
    anyLastState(team_id)      AS team_id,

    minState(ts) AS first_ts,
    maxState(ts) AS last_ts
FROM tokenomics.event_raw
WHERE endsWith(event_name, '.step_start')
   OR endsWith(event_name, '.step_end')
   OR endsWith(event_name, '.first_token')
   OR endsWith(event_name, '.api_request')
   OR endsWith(event_name, '.request_context')
GROUP BY tenant_id, session_id, tool, turn, step;

CREATE TABLE IF NOT EXISTS tokenomics.agg_session_tool_call
(
    tenant_id           LowCardinality(String),
    session_id          String,
    tool                LowCardinality(String),
    -- dsh's own id when it has one; `tool_use_id` is Claude Code's name for
    -- the same concept, on the tool_result side only (it never emits a
    -- tool_call event at all). Rows with neither are excluded below: Claude
    -- Code's tool_result can arrive with no id, and for those there is no
    -- call to pair -- `sessions.session_panel` falls back to
    -- `fact_tool_result.duration_ms` for that session instead.
    call_id             String,

    call_ts             AggregateFunction(min, DateTime64(3)),
    result_ts           AggregateFunction(min, DateTime64(3)),
    tool_name           AggregateFunction(any, String),
    turn                AggregateFunction(any, UInt32),
    step                AggregateFunction(any, UInt32),
    success             AggregateFunction(anyLast, UInt8),
    -- Claude Code reports its own tool duration on the result event; dsh needs
    -- call_ts/result_ts instead. Both are carried so the reader can prefer the
    -- measured call-to-result span and fall back to this per call.
    vendor_duration_ms  AggregateFunction(sum, UInt32)
)
ENGINE = AggregatingMergeTree
ORDER BY (tenant_id, session_id, tool, call_id);

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_session_tool_call
TO tokenomics.agg_session_tool_call AS
SELECT
    tenant_id,
    session_id,
    tool,
    if(attributes['call_id'] != '', attributes['call_id'], attributes['tool_use_id']) AS call_id,

    minIfState(ts, endsWith(event_name, '.tool_call'))   AS call_ts,
    minIfState(ts, endsWith(event_name, '.tool_result')) AS result_ts,
    anyIfState(
        attributes['tool_name'],
        endsWith(event_name, '.tool_call') OR endsWith(event_name, '.tool_result')
    )                                                     AS tool_name,
    anyIfState(
        toUInt32OrZero(attributes['turn']),
        endsWith(event_name, '.tool_call') OR endsWith(event_name, '.tool_result')
    )                                                     AS turn,
    anyIfState(
        toUInt32OrZero(attributes['step']),
        endsWith(event_name, '.tool_call') OR endsWith(event_name, '.tool_result')
    )                                                     AS step,
    anyLastIfState(
        attributes['success'] != 'false',
        endsWith(event_name, '.tool_result')
    )                                                     AS success,
    sumIfState(
        toUInt32(toFloat64OrZero(attributes['duration_ms'])),
        endsWith(event_name, '.tool_result')
    )                                                     AS vendor_duration_ms
FROM tokenomics.event_raw
WHERE (endsWith(event_name, '.tool_call') OR endsWith(event_name, '.tool_result'))
  AND if(attributes['call_id'] != '', attributes['call_id'], attributes['tool_use_id']) != ''
GROUP BY tenant_id, session_id, tool, call_id;
