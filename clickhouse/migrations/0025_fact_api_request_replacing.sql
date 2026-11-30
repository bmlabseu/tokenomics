-- Replayed batches are free: fact_api_request deduplicates by request_uid.
--
-- `event_uid`/`request_uid` has been deterministic since 0018 (metric path)
-- and 0020 (event path) -- a batch the OTLP exporter buffers on disk and
-- resends after a network failure or a writer restart produces the *same*
-- identity on replay. What was still missing is anything that collapses two
-- rows sharing that identity: `fact_api_request` is a plain MergeTree, so a
-- replayed batch simply inserted a second, fully-priced copy of the same
-- request. `v_request_attributed`'s own GROUP BY (0016) happens to absorb
-- this for its readers -- the PR/repo/coverage rollups -- because every
-- grouped column, cost and token counts included, is identical between the
-- original and the replay, so they collapse into one output row. Nothing
-- protected a *direct* reader: `analytics.tasks.rebuild`'s developer/team/
-- agent rollups, `analytics.sessions`'s per-session totals and timeline, and
-- `reconcile_smoke` all summed the raw table and would double-count forever
-- once a replayed day was aggregated into an AggregatingMergeTree state.
--
-- The fix: `fact_api_request` becomes a ReplacingMergeTree. `ORDER BY` keeps
-- its existing prefix, `(tenant_id, toDate(ts), session_id, ts)` -- the one
-- every day/session-scoped query in this codebase (the hourly per-tenant
-- rebuild chief among them) relies on for index pruning -- and appends
-- `request_uid`. This is not a compromise on "keyed so that (tenant_id,
-- request_uid) collapses": `request_uid` is itself a deterministic hash of
-- exactly `tenant_id`, `session_id`, `ts` and a few other stable fields (see
-- `otlp_writer._stable_event_uid`), so two rows can never share a
-- `request_uid` without also sharing `toDate(ts)` and `session_id`. Ordering
-- by the wider tuple therefore dedups on the narrower one as a corollary,
-- while a bare `(tenant_id, request_uid)` key would have thrown away the
-- sparse-index pruning every rollup query depends on for a benefit this
-- table already gets for free.
--
-- `ingested_at` is the version column, not `ts`: a genuine replay carries an
-- identical `ts` to the original (it is the same event), so `ts` cannot
-- prefer one copy over the other, and a deliberate correction (a future
-- reprocessing job that re-derives a row) should always beat what is already
-- there. `now()` at insert time gives that "last write wins" property.
--
-- Materialised views bind to their target table by UUID at CREATE time under
-- the Atomic database engine, not by name -- a bare `RENAME TABLE` swap would
-- leave `mv_api_request`/`mv_metric_fact` silently writing into the table
-- under its *old*, renamed-away name. So both are dropped and recreated
-- after the swap, verbatim from 0019 (the column lists and SELECTs are
-- unchanged; only the table underneath the name changed).
--
-- Materialised views do not backfill and neither does this migration:
-- existing duplicate rows already on disk are not squashed here (there is no
-- way to know how many were affected without scanning 400 days of history
-- for a fix that only matters once), but a `FINAL`-aware reader now sees a
-- correct answer from this point forward, exactly the "changes what lands
-- from the next insert onward" convention 0019/0021 already established.

CREATE TABLE tokenomics.fact_api_request_v2
(
    `tenant_id` LowCardinality(String),
    `ts` DateTime64(3),
    `session_id` String,
    `user_email` String,
    `user_account_uuid` String,
    `organization_id` String,
    `model` LowCardinality(String),
    `query_source` LowCardinality(String),
    `speed` LowCardinality(String),
    `effort` LowCardinality(String),
    `input_tokens` UInt64,
    `output_tokens` UInt64,
    `cache_read_tokens` UInt64,
    `cache_creation_tokens` UInt64,
    `cost_usd_vendor_micros` UInt64,
    `duration_ms` UInt32,
    `request_id` String,
    `agent_name` LowCardinality(String),
    `skill_name` LowCardinality(String),
    `plugin_name` LowCardinality(String),
    `mcp_server_name` LowCardinality(String),
    `team_id` LowCardinality(String),
    `department` LowCardinality(String),
    `cost_center` LowCardinality(String),
    `app_entrypoint` LowCardinality(String),
    `terminal_type` LowCardinality(String),
    `app_version` LowCardinality(String),
    `request_uid` UUID DEFAULT generateUUIDv4(),
    `developer_id` String DEFAULT '',
    `tool` LowCardinality(String) DEFAULT 'claude_code',
    `tool_version` LowCardinality(String) DEFAULT '',
    `tokens_reasoning` UInt64 DEFAULT 0,
    `billing_unit` LowCardinality(String) DEFAULT 'token',
    `billing_qty_micros` UInt64 DEFAULT 0,
    `context_source` LowCardinality(String) DEFAULT '',
    `cost_usd_derived_micros` UInt64 DEFAULT 0,
    `billing_mode` LowCardinality(String) DEFAULT '',
    `subject_type` LowCardinality(String) DEFAULT 'person',
    `agent_service` LowCardinality(String) DEFAULT '',
    `agent_environment` LowCardinality(String) DEFAULT '',
    `owning_team` LowCardinality(String) DEFAULT '',
    `customer` String DEFAULT '',
    `ingested_at` DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(ts)
ORDER BY (tenant_id, toDate(ts), session_id, ts, request_uid)
TTL toDateTime(ts) + INTERVAL 400 DAY;

INSERT INTO tokenomics.fact_api_request_v2
(
    tenant_id, ts, session_id, user_email, user_account_uuid, organization_id,
    model, query_source, speed, effort,
    input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
    cost_usd_vendor_micros, duration_ms, request_id,
    agent_name, skill_name, plugin_name, mcp_server_name,
    team_id, department, cost_center, app_entrypoint, terminal_type, app_version,
    request_uid, developer_id, tool, tool_version, tokens_reasoning,
    billing_unit, billing_qty_micros, context_source, cost_usd_derived_micros,
    billing_mode, subject_type, agent_service, agent_environment, owning_team, customer
)
SELECT
    tenant_id, ts, session_id, user_email, user_account_uuid, organization_id,
    model, query_source, speed, effort,
    input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
    cost_usd_vendor_micros, duration_ms, request_id,
    agent_name, skill_name, plugin_name, mcp_server_name,
    team_id, department, cost_center, app_entrypoint, terminal_type, app_version,
    request_uid, developer_id, tool, tool_version, tokens_reasoning,
    billing_unit, billing_qty_micros, context_source, cost_usd_derived_micros,
    billing_mode, subject_type, agent_service, agent_environment, owning_team, customer
FROM tokenomics.fact_api_request;

RENAME TABLE
    tokenomics.fact_api_request TO tokenomics.fact_api_request_v1_retired,
    tokenomics.fact_api_request_v2 TO tokenomics.fact_api_request;

DROP TABLE tokenomics.fact_api_request_v1_retired;

DROP VIEW IF EXISTS tokenomics.mv_api_request;

CREATE MATERIALIZED VIEW tokenomics.mv_api_request TO tokenomics.fact_api_request
(
    `tenant_id` LowCardinality(String),
    `ts` DateTime64(3),
    `session_id` String,
    `request_uid` UUID,
    `user_email` String,
    `user_account_uuid` String,
    `organization_id` String,
    `developer_id` String,
    `tool` LowCardinality(String),
    `tool_version` LowCardinality(String),
    `model` String,
    `query_source` String,
    `speed` String,
    `effort` String,
    `input_tokens` UInt64,
    `output_tokens` UInt64,
    `cache_read_tokens` UInt64,
    `cache_creation_tokens` UInt64,
    `tokens_reasoning` UInt64,
    `billing_unit` LowCardinality(String),
    `billing_qty_micros` UInt64,
    `context_source` LowCardinality(String),
    `cost_usd_vendor_micros` UInt64,
    `cost_usd_derived_micros` UInt64,
    `duration_ms` UInt32,
    `request_id` String,
    `agent_name` String,
    `skill_name` String,
    `plugin_name` String,
    `mcp_server_name` String,
    `team_id` LowCardinality(String),
    `department` String,
    `cost_center` String,
    `app_entrypoint` String,
    `terminal_type` String,
    `app_version` String,
    `billing_mode` LowCardinality(String)
)
AS SELECT
    tenant_id,
    ts,
    session_id,
    event_uid AS request_uid,
    user_email,
    user_account_uuid,
    organization_id,
    developer_id,
    tool,
    tool_version,
    attributes['model'] AS model,
    attributes['query_source'] AS query_source,
    attributes['speed'] AS speed,
    attributes['effort'] AS effort,
    toUInt64(toFloat64OrZero(attributes['input_tokens'])) AS input_tokens,
    toUInt64(toFloat64OrZero(attributes['output_tokens'])) AS output_tokens,
    toUInt64(toFloat64OrZero(attributes['cache_read_tokens'])) AS cache_read_tokens,
    toUInt64(toFloat64OrZero(attributes['cache_creation_tokens'])) AS cache_creation_tokens,
    tokens_reasoning,
    billing_unit,
    billing_qty_micros,
    context_source,
    if((attributes['cost_usd_micros']) != '', toUInt64(toFloat64OrZero(attributes['cost_usd_micros'])), toUInt64(round(toFloat64OrZero(attributes['cost_usd']) * 1000000))) AS cost_usd_vendor_micros,
    cost_usd_derived_micros,
    toUInt32(toFloat64OrZero(attributes['duration_ms'])) AS duration_ms,
    attributes['request_id'] AS request_id,
    attributes['agent.name'] AS agent_name,
    attributes['skill.name'] AS skill_name,
    attributes['plugin.name'] AS plugin_name,
    attributes['mcp_server.name'] AS mcp_server_name,
    team_id,
    resource['department'] AS department,
    resource['cost_center'] AS cost_center,
    attributes['app.entrypoint'] AS app_entrypoint,
    attributes['terminal.type'] AS terminal_type,
    attributes['app.version'] AS app_version,
    billing_mode
FROM tokenomics.event_raw
WHERE endsWith(event_name, '.api_request');

DROP VIEW IF EXISTS tokenomics.mv_metric_fact;

CREATE MATERIALIZED VIEW tokenomics.mv_metric_fact TO tokenomics.fact_api_request
(
    `tenant_id` LowCardinality(String),
    `ts` DateTime64(3),
    `session_id` String,
    `user_email` String,
    `user_account_uuid` String,
    `organization_id` String,
    `model` LowCardinality(String),
    `query_source` LowCardinality(String),
    `speed` String,
    `effort` String,
    `input_tokens` UInt64,
    `output_tokens` UInt64,
    `cache_read_tokens` UInt64,
    `cache_creation_tokens` UInt64,
    `cost_usd_vendor_micros` UInt64,
    `duration_ms` UInt8,
    `request_id` String,
    `agent_name` String,
    `skill_name` String,
    `plugin_name` String,
    `mcp_server_name` String,
    `team_id` LowCardinality(String),
    `department` String,
    `cost_center` String,
    `app_entrypoint` String,
    `terminal_type` String,
    `app_version` LowCardinality(String),
    `request_uid` UUID,
    `developer_id` String,
    `tool` LowCardinality(String),
    `tool_version` LowCardinality(String),
    `tokens_reasoning` UInt8,
    `billing_unit` String,
    `billing_qty_micros` UInt8,
    `context_source` String,
    `cost_usd_derived_micros` UInt64,
    `billing_mode` LowCardinality(String)
)
AS SELECT
    tenant_id,
    ts,
    session_id,
    user_email,
    '' AS user_account_uuid,
    attributes['organization.id'] AS organization_id,
    model,
    query_source,
    '' AS speed,
    attributes['effort'] AS effort,
    if(token_type = 'input', tokens, 0) AS input_tokens,
    if(token_type = 'output', tokens, 0) AS output_tokens,
    if(token_type = 'cache_read', tokens, 0) AS cache_read_tokens,
    if(token_type = 'cache_creation', tokens, 0) AS cache_creation_tokens,
    cost_usd_vendor_micros,
    0 AS duration_ms,
    '' AS request_id,
    '' AS agent_name,
    attributes['skill.name'] AS skill_name,
    attributes['plugin.name'] AS plugin_name,
    attributes['mcp_server.name'] AS mcp_server_name,
    team_id,
    resource['department'] AS department,
    resource['cost_center'] AS cost_center,
    attributes['app.entrypoint'] AS app_entrypoint,
    attributes['terminal.type'] AS terminal_type,
    tool_version AS app_version,
    toUUID(concat(substring(hex(MD5(uid_key)), 1, 8), '-', substring(hex(MD5(uid_key)), 9, 4), '-', substring(hex(MD5(uid_key)), 13, 4), '-', substring(hex(MD5(uid_key)), 17, 4), '-', substring(hex(MD5(uid_key)), 21, 12))) AS request_uid,
    developer_id,
    tool,
    tool_version,
    0 AS tokens_reasoning,
    'tokens' AS billing_unit,
    0 AS billing_qty_micros,
    'metric' AS context_source,
    cost_usd_derived_micros,
    billing_mode
FROM
(
    SELECT
        *,
        concat(tenant_id, '|', session_id, '|', toString(ts), '|', model, '|', token_type, '|', metric_name, '|', query_source, '|', arrayStringConcat(arrayMap(k -> concat(k, '=', attributes[k]), arraySort(mapKeys(attributes))), '&')) AS uid_key
    FROM tokenomics.metric_raw
    WHERE (endsWith(metric_name, '.token.usage') OR endsWith(metric_name, '.cost.usage'))
      AND is_delta
);
