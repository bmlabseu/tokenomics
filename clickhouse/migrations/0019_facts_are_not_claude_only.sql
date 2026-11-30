-- Facts are not Claude Code only.
--
-- `fact_api_request.tool` has existed since 0002 and has only ever held one
-- value, because both producers matched a literal `claude_code.` event name.
-- The decoder has meanwhile understood codex, cursor, opencode, copilot and
-- gemini_cli for as long: `enrich.tool_of` maps the event-name prefix and
-- stamps the column. So every non-Claude agent a customer ran was decoded,
-- stamped, written to event_raw -- and then silently dropped at the fact
-- boundary, which is the worst of the available failure modes because the raw
-- events are right there and every dashboard reads zero.
--
-- Matching on the suffix rather than a list of known agents is deliberate. An
-- agent we have never seen lands with tool='unknown', which is a row someone
-- can find and name later. A filter listing the six we know about would go on
-- dropping the seventh in silence, and dropping data is not a safer default
-- than labelling it.
--
-- Materialised views do not backfill: this changes what lands from the next
-- insert onward, and history stays as it was recorded.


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

DROP VIEW IF EXISTS tokenomics.mv_tool_decision;

CREATE MATERIALIZED VIEW tokenomics.mv_tool_decision TO tokenomics.fact_tool_decision
(
    `tenant_id` LowCardinality(String),
    `ts` DateTime64(3),
    `session_id` String,
    `user_email` String,
    `developer_id` String,
    `tool` LowCardinality(String),
    `tool_name` String,
    `decision` String,
    `source` String,
    `team_id` LowCardinality(String)
)
AS SELECT
    tenant_id,
    ts,
    session_id,
    user_email,
    developer_id,
    tool,
    attributes['tool_name'] AS tool_name,
    attributes['decision'] AS decision,
    attributes['source'] AS source,
    team_id
FROM tokenomics.event_raw
WHERE endsWith(event_name, '.tool_decision');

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
