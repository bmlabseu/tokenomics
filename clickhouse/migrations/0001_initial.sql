-- Tokenomics analytical store.
--
-- Split of responsibility with Postgres:
--   Postgres   = control plane. Tenants, users, ingest keys, repo/PR records,
--                identity mappings, consent + retention policy. Mutable, small,
--                transactional, the source of truth for anything a human edits.
--   ClickHouse = fact store. Every telemetry event ever received. Append-only,
--                large, never the source of truth for configuration.
--
-- Nothing writes here except our own writer process (backend/otlp/management/
-- commands/otlp_writer.py) and the Django jobs that maintain the two dimension
-- tables. Because we decode OTLP ourselves rather than running a collector,
-- these column names are ours and are stable across OpenTelemetry releases.

CREATE DATABASE IF NOT EXISTS tokenomics;

-- ---------------------------------------------------------------------------
-- 1. Landing tables
-- ---------------------------------------------------------------------------
-- Every Claude Code log record, flattened. The columns every query filters or
-- groups on are promoted out of the attribute map; everything else stays in the
-- map so a new CLI attribute is queryable the day it ships, without a migration
-- and without losing it in the meantime.

CREATE TABLE IF NOT EXISTS tokenomics.event_raw
(
    tenant_id           LowCardinality(String),
    ts                  DateTime64(3),
    event_name          LowCardinality(String),

    -- The join key to everything git-related. See session_interval below.
    session_id          String,

    user_email          String,
    user_account_uuid   String,
    organization_id     String,
    team_id             LowCardinality(String),

    trace_id            String,
    span_id             String,

    attributes          Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    resource            Map(LowCardinality(String), String) CODEC(ZSTD(1)),

    INDEX idx_event event_name TYPE set(64) GRANULARITY 4
)
ENGINE = MergeTree
PARTITION BY toYYYYMMDD(ts)
ORDER BY (tenant_id, toDate(ts), event_name, session_id, ts)
-- The audit trail and the reprocessing source. 90 days is enough to rebuild any
-- rollup after a bug; the rollups themselves live for years. Per-tenant
-- retention shorter than this is enforced by a Django job issuing ALTER DELETE,
-- since TTL cannot be expressed per tenant.
TTL toDateTime(ts) + INTERVAL 90 DAY
SETTINGS index_granularity = 8192;

CREATE TABLE IF NOT EXISTS tokenomics.metric_raw
(
    tenant_id           LowCardinality(String),
    ts                  DateTime64(3),
    metric_name         LowCardinality(String),
    value               Float64,
    -- Claude Code exports delta temporality by default, which sums correctly
    -- across restarts. Cumulative points would need per-series state we do not
    -- keep, so they are flagged and excluded from sums rather than silently
    -- double-counted.
    is_delta            Bool,
    session_id          String,
    user_email          String,
    team_id             LowCardinality(String),
    attributes          Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    resource            Map(LowCardinality(String), String) CODEC(ZSTD(1))
)
ENGINE = MergeTree
PARTITION BY toYYYYMMDD(ts)
ORDER BY (tenant_id, toDate(ts), metric_name, ts)
TTL toDateTime(ts) + INTERVAL 90 DAY;

-- ---------------------------------------------------------------------------
-- 2. Typed fact tables
-- ---------------------------------------------------------------------------
-- Reading Map() columns works but costs a map lookup per row on every read.
-- These materialised views flatten the two events carrying nearly all the value
-- into typed columns, at the cost of storing them twice. Cheap trade: the fact
-- tables are a fraction of the raw size and every dashboard query hits them.

CREATE TABLE IF NOT EXISTS tokenomics.fact_api_request
(
    tenant_id           LowCardinality(String),
    ts                  DateTime64(3),
    session_id          String,

    user_email          String,
    user_account_uuid   String,
    organization_id     String,

    model               LowCardinality(String),
    query_source        LowCardinality(String),
    speed               LowCardinality(String),
    effort              LowCardinality(String),

    input_tokens        UInt64,
    output_tokens       UInt64,
    cache_read_tokens   UInt64,
    cache_creation_tokens UInt64,
    -- Integer micros, never float. This is money-shaped data and float
    -- accumulation over millions of rows drifts visibly on a page a CFO reads.
    cost_usd_micros     UInt64,

    duration_ms         UInt32,
    request_id          String,

    -- Which subagent / skill / plugin / MCP server spent this.
    agent_name          LowCardinality(String),
    skill_name          LowCardinality(String),
    plugin_name         LowCardinality(String),
    mcp_server_name     LowCardinality(String),

    team_id             LowCardinality(String),
    department          LowCardinality(String),
    cost_center         LowCardinality(String),

    app_entrypoint      LowCardinality(String),
    terminal_type       LowCardinality(String),
    app_version         LowCardinality(String)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (tenant_id, toDate(ts), session_id, ts)
TTL toDateTime(ts) + INTERVAL 400 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_api_request
TO tokenomics.fact_api_request AS
SELECT
    tenant_id,
    ts,
    session_id,
    user_email,
    user_account_uuid,
    organization_id,
    attributes['model']                                    AS model,
    attributes['query_source']                             AS query_source,
    attributes['speed']                                    AS speed,
    attributes['effort']                                   AS effort,
    toUInt64OrZero(attributes['input_tokens'])             AS input_tokens,
    toUInt64OrZero(attributes['output_tokens'])            AS output_tokens,
    toUInt64OrZero(attributes['cache_read_tokens'])        AS cache_read_tokens,
    toUInt64OrZero(attributes['cache_creation_tokens'])    AS cache_creation_tokens,
    -- The CLI emits both cost_usd (float) and cost_usd_micros (integer).
    -- Prefer the integer; fall back only when it is absent.
    if(attributes['cost_usd_micros'] != '',
       toUInt64OrZero(attributes['cost_usd_micros']),
       toUInt64(round(toFloat64OrZero(attributes['cost_usd']) * 1000000)))
                                                           AS cost_usd_micros,
    toUInt32OrZero(attributes['duration_ms'])              AS duration_ms,
    attributes['request_id']                               AS request_id,
    attributes['agent.name']                               AS agent_name,
    attributes['skill.name']                               AS skill_name,
    attributes['plugin.name']                              AS plugin_name,
    attributes['mcp_server.name']                          AS mcp_server_name,
    team_id,
    resource['department']                                 AS department,
    resource['cost_center']                                AS cost_center,
    attributes['app.entrypoint']                           AS app_entrypoint,
    attributes['terminal.type']                            AS terminal_type,
    attributes['app.version']                              AS app_version
FROM tokenomics.event_raw
WHERE event_name = 'claude_code.api_request';

CREATE TABLE IF NOT EXISTS tokenomics.fact_tool_result
(
    tenant_id           LowCardinality(String),
    ts                  DateTime64(3),
    session_id          String,
    user_email          String,
    tool_name           LowCardinality(String),
    tool_use_id         String,
    success             Bool,
    duration_ms         UInt32,
    error_type          LowCardinality(String),
    decision_source     LowCardinality(String),
    team_id             LowCardinality(String)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (tenant_id, toDate(ts), session_id, ts)
TTL toDateTime(ts) + INTERVAL 400 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_tool_result
TO tokenomics.fact_tool_result AS
SELECT
    tenant_id,
    ts,
    session_id,
    user_email,
    attributes['tool_name']                        AS tool_name,
    attributes['tool_use_id']                      AS tool_use_id,
    attributes['success'] = 'true'                 AS success,
    toUInt32OrZero(attributes['duration_ms'])      AS duration_ms,
    attributes['error_type']                       AS error_type,
    attributes['decision_source']                  AS decision_source,
    team_id
FROM tokenomics.event_raw
WHERE event_name = 'claude_code.tool_result';

-- ---------------------------------------------------------------------------
-- 3. Dimensions written by Django
-- ---------------------------------------------------------------------------

-- The session timeline. One row per contiguous period during which a session
-- was pointed at one (repo, branch). Built by the backend from the hook records
-- in agent/hooks/cc_context.py.
--
-- This is what makes per-PR cost possible. A session is not one repo and one
-- branch: developers switch branches mid-session, work in monorepos, and run
-- worktrees. Attributing a whole session to whatever branch it started on is
-- the single easiest way to produce numbers that look right and are wrong.
CREATE TABLE IF NOT EXISTS tokenomics.session_interval
(
    tenant_id           LowCardinality(String),
    session_id          String,
    seq                 UInt16,
    repo_key            String,
    branch              String,
    head_sha            String,
    valid_from          DateTime64(3),
    valid_to            DateTime64(3),
    updated_at          DateTime DEFAULT now()
)
-- ReplacingMergeTree because valid_to is written as an open interval on
-- SessionStart and closed later; the same (session, seq) is upserted.
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, session_id, seq);

-- Branch -> PR, populated from VCS webhooks. Time-bounded because branch names
-- are reused: `fix/login` may be three different PRs over six months.
CREATE TABLE IF NOT EXISTS tokenomics.branch_pr
(
    tenant_id           LowCardinality(String),
    repo_key            String,
    branch              String,
    pr_number           UInt32,
    opened_at           DateTime64(3),
    closed_at           DateTime64(3),
    updated_at          DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, repo_key, branch, opened_at);

-- ---------------------------------------------------------------------------
-- 4. The attribution query
-- ---------------------------------------------------------------------------
-- Every api_request is placed on the session timeline by timestamp, then the
-- resulting (repo, branch) is mapped to a PR open at that moment.
--
-- ASOF JOIN is the whole trick: for each event it picks the most recent
-- interval that had already started, which is exactly "which branch was this
-- session on when this request was billed". A plain range join would need a
-- cross product; ASOF does it in one pass.

CREATE VIEW IF NOT EXISTS tokenomics.v_request_attributed AS
SELECT
    f.tenant_id,
    f.ts,
    f.session_id,
    f.user_email,
    f.model,
    f.cost_usd_micros,
    f.input_tokens,
    f.output_tokens,
    f.cache_read_tokens,
    f.cache_creation_tokens,
    si.repo_key,
    si.branch,
    -- The PR's time bounds cannot live in the ON clause: ClickHouse rejects a
    -- join condition comparing a left and a right column outside ASOF.
    if(f.ts >= pr.opened_at AND f.ts <= pr.closed_at, pr.pr_number, 0) AS pr_number,
    -- Confidence is surfaced to the UI, never hidden. "This PR cost EUR 47" and
    -- "this PR probably cost EUR 47" are different claims and customers making
    -- staffing decisions deserve to know which one they are reading.
    multiIf(
        si.repo_key = '',            'unattributed',
        pr_number = 0,               'repo_only',
        'branch_inferred'
    ) AS attribution
FROM tokenomics.fact_api_request AS f
ASOF LEFT JOIN
(
    SELECT tenant_id, session_id, repo_key, branch, valid_from
    FROM tokenomics.session_interval FINAL
) AS si
    ON f.tenant_id = si.tenant_id
   AND f.session_id = si.session_id
   AND f.ts >= si.valid_from
LEFT JOIN
(
    SELECT tenant_id, repo_key, branch, pr_number, opened_at, closed_at
    FROM tokenomics.branch_pr FINAL
) AS pr
    ON f.tenant_id = pr.tenant_id
   AND si.repo_key = pr.repo_key
   AND si.branch = pr.branch;

-- ---------------------------------------------------------------------------
-- 5. Rollups
-- ---------------------------------------------------------------------------
-- The dashboard must not scan the fact table. These aggregate at write time.

CREATE TABLE IF NOT EXISTS tokenomics.agg_developer_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    user_email          String,
    team_id             LowCardinality(String),
    model               LowCardinality(String),
    requests            AggregateFunction(count, UInt64),
    cost_usd_micros     AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64),
    cache_read_tokens   AggregateFunction(sum, UInt64),
    sessions            AggregateFunction(uniq, String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, user_email, team_id, model)
-- Rollups outlive raw events: year-over-year comparison is a core feature and
-- the storage cost is negligible once aggregated.
TTL day + INTERVAL 1095 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_developer_daily
TO tokenomics.agg_developer_daily AS
SELECT
    tenant_id,
    toDate(ts)                      AS day,
    user_email,
    team_id,
    model,
    countState(toUInt64(1))         AS requests,
    sumState(cost_usd_micros)       AS cost_usd_micros,
    sumState(input_tokens)          AS input_tokens,
    sumState(output_tokens)         AS output_tokens,
    sumState(cache_read_tokens)     AS cache_read_tokens,
    uniqState(session_id)           AS sessions
FROM tokenomics.fact_api_request
GROUP BY tenant_id, day, user_email, team_id, model;

-- ---------------------------------------------------------------------------
-- 6. Ingest health
-- ---------------------------------------------------------------------------
-- Every export we accept, counted. Answers "is this tenant's rollout actually
-- working" and "which developers have the settings but are not reporting",
-- which is the first question support will be asked.

CREATE TABLE IF NOT EXISTS tokenomics.agg_ingest_hourly
(
    tenant_id           LowCardinality(String),
    hour                DateTime,
    signal              LowCardinality(String),
    exports             UInt64,
    accepted            UInt64,
    rejected            UInt64
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (tenant_id, hour, signal)
TTL hour + INTERVAL 400 DAY;
