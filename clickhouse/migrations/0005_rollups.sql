-- Rollups. Every interactive query reads one of these; none of them reads
-- v_request_attributed, which is an ASOF join plus a range join over two FINAL
-- subqueries -- fine nightly, a cliff under a dashboard refresh.
--
-- The PR, repo and coverage rollups therefore cannot be materialised views:
-- their grain only exists after attribution. analytics.tasks.rollup_pr_daily
-- reads the view once and writes the states here.

DROP TABLE IF EXISTS tokenomics.agg_developer_daily;

CREATE TABLE tokenomics.agg_developer_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    developer_id        String,
    user_email          SimpleAggregateFunction(any, String),
    team_id             LowCardinality(String),
    model               LowCardinality(String),
    tool                LowCardinality(String),
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros AggregateFunction(sum, UInt64),
    cost_usd_vendor_micros  AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64),
    cache_read_tokens   AggregateFunction(sum, UInt64),
    tokens_reasoning    AggregateFunction(sum, UInt64),
    sessions            AggregateFunction(uniq, String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, developer_id, team_id, model, tool)
-- Rollups outlive raw events: year-over-year comparison is a core feature and
-- the storage cost is negligible once aggregated.
TTL day + INTERVAL 1095 DAY;

CREATE MATERIALIZED VIEW tokenomics.mv_developer_daily
TO tokenomics.agg_developer_daily AS
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    developer_id,
    user_email,
    team_id,
    model,
    tool,
    countState(toUInt64(1))             AS requests,
    sumState(cost_usd_derived_micros)   AS cost_usd_derived_micros,
    sumState(cost_usd_vendor_micros)    AS cost_usd_vendor_micros,
    sumState(input_tokens)              AS input_tokens,
    sumState(output_tokens)             AS output_tokens,
    sumState(cache_read_tokens)         AS cache_read_tokens,
    sumState(tokens_reasoning)          AS tokens_reasoning,
    uniqState(session_id)               AS sessions
FROM tokenomics.fact_api_request
GROUP BY tenant_id, day, developer_id, user_email, team_id, model, tool;

CREATE TABLE IF NOT EXISTS tokenomics.agg_team_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    team_id             LowCardinality(String),
    model               LowCardinality(String),
    tool                LowCardinality(String),
    -- The privacy floor is counted from this, so an unresolved developer_id
    -- must not collapse a whole team into one "developer" and defeat it.
    developers          AggregateFunction(uniq, String),
    requests            AggregateFunction(count, UInt64),
    sessions            AggregateFunction(uniq, String),
    cost_usd_derived_micros AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, team_id, model, tool)
TTL day + INTERVAL 1095 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_team_daily
TO tokenomics.agg_team_daily AS
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    team_id,
    model,
    tool,
    uniqState(if(developer_id != '', developer_id, user_email)) AS developers,
    countState(toUInt64(1))             AS requests,
    uniqState(session_id)               AS sessions,
    sumState(cost_usd_derived_micros)   AS cost_usd_derived_micros,
    sumState(input_tokens)              AS input_tokens,
    sumState(output_tokens)             AS output_tokens
FROM tokenomics.fact_api_request
GROUP BY tenant_id, day, team_id, model, tool;

CREATE TABLE IF NOT EXISTS tokenomics.agg_tool_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    tool                LowCardinality(String),
    tool_name           LowCardinality(String),
    source              LowCardinality(String),
    accepted            AggregateFunction(sum, UInt64),
    rejected            AggregateFunction(sum, UInt64),
    decisions           AggregateFunction(count, UInt64),
    sessions            AggregateFunction(uniq, String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, tool, tool_name, source)
TTL day + INTERVAL 1095 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_tool_daily
TO tokenomics.agg_tool_daily AS
SELECT
    tenant_id,
    toDate(ts)                                  AS day,
    tool,
    tool_name,
    source,
    sumState(toUInt64(decision = 'accept'))     AS accepted,
    sumState(toUInt64(decision = 'reject'))     AS rejected,
    countState(toUInt64(1))                     AS decisions,
    uniqState(session_id)                       AS sessions
FROM tokenomics.fact_tool_decision
GROUP BY tenant_id, day, tool, tool_name, source;

-- Written by analytics.tasks.rollup_pr_daily.
CREATE TABLE IF NOT EXISTS tokenomics.agg_pr_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    pr_number           UInt32,
    repo_key            String,
    branch              SimpleAggregateFunction(any, String),
    sessions            AggregateFunction(uniq, String),
    developers          AggregateFunction(uniq, String),
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros     AggregateFunction(sum, UInt64),
    cost_exact_micros           AggregateFunction(sum, UInt64),
    cost_inferred_strong_micros AggregateFunction(sum, UInt64),
    cost_inferred_weak_micros   AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64),
    first_activity      SimpleAggregateFunction(min, DateTime64(3)),
    last_activity       SimpleAggregateFunction(max, DateTime64(3))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, repo_key, pr_number)
TTL day + INTERVAL 1095 DAY;

CREATE TABLE IF NOT EXISTS tokenomics.agg_repo_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    repo_key            String,
    sessions            AggregateFunction(uniq, String),
    developers          AggregateFunction(uniq, String),
    pull_requests       AggregateFunction(uniq, UInt32),
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, repo_key)
TTL day + INTERVAL 1095 DAY;

-- The honesty panel: a per-PR breakdown covering 60% of spend is misleading
-- unless the other 40% is in the same frame. The four buckets sum to the total.
CREATE TABLE IF NOT EXISTS tokenomics.agg_coverage_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros     AggregateFunction(sum, UInt64),
    cost_exact_micros           AggregateFunction(sum, UInt64),
    cost_inferred_strong_micros AggregateFunction(sum, UInt64),
    cost_inferred_weak_micros   AggregateFunction(sum, UInt64),
    cost_unattributed_micros    AggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day)
TTL day + INTERVAL 1095 DAY;
