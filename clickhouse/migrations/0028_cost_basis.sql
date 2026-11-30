-- Cost confidence, persisted instead of discarded.
--
-- `enrich.py` has computed `cost_complete` (event path) and `cost_is_floor`
-- (metric path) since 0002/0013, and both have been thrown away at the writer
-- boundary the whole time: neither name appears in `EVENT_COLUMNS`,
-- `METRIC_COLUMNS`, or anywhere in this schema. The result is that a price-book
-- gap -- an unpriced model, a cache-write count with no duration split -- lands
-- as `cost_usd_derived_micros = 0`, which is bit-for-bit indistinguishable from
-- a model that is genuinely free. Nothing downstream of the fact table can
-- tell the two apart, which is exactly the "wrong-looking-right" failure this
-- codebase treats as worse than a visible gap.
--
-- `cost_basis` replaces both discarded flags with one closed vocabulary,
-- computed once in `enrich.py` rather than re-derived per query:
--   'complete'  every token type on the request was priced outright.
--   'floor'     priced, but at least one token type's rate is a floor (an
--               undifferentiated cache-write count, priced at the cheaper of
--               the two durations it could have been).
--   'estimated' the token counts themselves are a char-count estimate, not a
--               vendor-reported number (`tokenomics.tokens_estimated = "true"`,
--               Feature 5's local readers).
--   'unpriced'  no price book entry matched at all; cost is 0 and known wrong.
--   ''          the row predates this migration and carries no confidence
--               information -- never treated as 'complete' by a reader, which
--               is why the column has no non-empty default.
--
-- Following the 0019/0021 convention: no backfill. A materialised view cannot
-- retroactively classify a row that is already on disk, and scanning 90-400
-- days of history to do it by hand would only matter once, for a column whose
-- whole value is what it captures from here on. `cost_basis = ''` is what a
-- pre-migration row keeps, forever, and no reader may treat that as
-- 'complete'.
--
-- Same reasoning as 0019/0021/0025's own comments: `mv_api_request` and
-- `mv_metric_fact` bind to `fact_api_request` by UUID at CREATE time under the
-- Atomic database engine, so they must be dropped and recreated (verbatim,
-- plus this one column) rather than left pointing at a table that has grown a
-- column their stored SELECT does not know about.

ALTER TABLE tokenomics.event_raw
    ADD COLUMN IF NOT EXISTS cost_basis LowCardinality(String) DEFAULT '';

ALTER TABLE tokenomics.metric_raw
    ADD COLUMN IF NOT EXISTS cost_basis LowCardinality(String) DEFAULT '';

ALTER TABLE tokenomics.fact_api_request
    ADD COLUMN IF NOT EXISTS cost_basis LowCardinality(String) DEFAULT '';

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
    `cost_basis` LowCardinality(String),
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
    cost_basis,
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
    `cost_basis` LowCardinality(String),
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
    cost_basis,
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
