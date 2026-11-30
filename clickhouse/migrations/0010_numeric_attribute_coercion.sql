-- Token counts arrive as either "1500" or "1500.0" and only the first parsed.
--
-- OTLP carries a number as int_value or double_value; the decoder renders both
-- to strings before they reach the attribute map. toUInt64OrZero('1500.0')
-- returns 0, so an exporter that picks double_value produced a fact row with
-- every token count zero, a zero vendor cost and a zero duration. Nothing
-- failed: the row landed, the rollups summed it, and the dashboard showed a
-- session that used no tokens. toFloat64OrZero parses both spellings, and
-- toUInt64 then truncates -- never rounds, because these are billed counts.
--
-- The same defect in the Python enrichment path zeroed derived cost as well;
-- that is fixed in otlp/enrich.py and covered by tests/test_token_coercion.py.

-- The rollup MV reads columns this view feeds and would fail every insert while
-- the source view is missing, so it is dropped and recreated alongside.
DROP VIEW IF EXISTS tokenomics.mv_api_request;

CREATE MATERIALIZED VIEW tokenomics.mv_api_request
TO tokenomics.fact_api_request AS
SELECT
    tenant_id,
    ts,
    session_id,
    event_uid                                              AS request_uid,
    user_email,
    user_account_uuid,
    organization_id,
    developer_id,
    tool,
    tool_version,
    attributes['model']                                    AS model,
    attributes['query_source']                             AS query_source,
    attributes['speed']                                    AS speed,
    attributes['effort']                                   AS effort,
    toUInt64(toFloat64OrZero(attributes['input_tokens']))          AS input_tokens,
    toUInt64(toFloat64OrZero(attributes['output_tokens']))         AS output_tokens,
    toUInt64(toFloat64OrZero(attributes['cache_read_tokens']))     AS cache_read_tokens,
    toUInt64(toFloat64OrZero(attributes['cache_creation_tokens'])) AS cache_creation_tokens,
    tokens_reasoning,
    billing_unit,
    billing_qty_micros,
    context_source,
    -- The CLI emits both cost_usd (float) and cost_usd_micros (integer).
    -- Prefer the integer; fall back only when it is absent.
    if(attributes['cost_usd_micros'] != '',
       toUInt64(toFloat64OrZero(attributes['cost_usd_micros'])),
       toUInt64(round(toFloat64OrZero(attributes['cost_usd']) * 1000000)))
                                                           AS cost_usd_vendor_micros,
    cost_usd_derived_micros,
    toUInt32(toFloat64OrZero(attributes['duration_ms']))   AS duration_ms,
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

-- Backfill, bounded to what the source can actually reproduce.
--
-- event_raw keeps 90 days and fact_api_request keeps 400, so a blanket
-- delete-and-rebuild would silently destroy 310 days of facts that no longer
-- have a source row. 80 days keeps a margin under the source TTL so a part
-- expiring mid-migration cannot take a fact row with it. Rows older than that
-- keep their zeroed token counts; nothing can recompute them.
--
-- The rollups hanging off fact_api_request are dropped first. They are
-- AggregatingMergeTree fed by materialised views, so re-inserting a fact row
-- fires them a second time while the DELETE above retracts nothing: leaving
-- them attached makes every rebuilt day count twice, and the error is invisible
-- because the totals still look like plausible money.
DROP VIEW IF EXISTS tokenomics.mv_developer_daily;
DROP VIEW IF EXISTS tokenomics.mv_team_daily;

DELETE FROM tokenomics.fact_api_request WHERE ts >= now() - INTERVAL 80 DAY;

-- Columns are named rather than positional: fact_api_request's physical order
-- is not the order this project writes them in, and a positional INSERT maps
-- model onto input_tokens.
INSERT INTO tokenomics.fact_api_request (
    tenant_id, ts, session_id, user_email, user_account_uuid, organization_id,
    model, query_source, speed, effort,
    input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
    cost_usd_vendor_micros, duration_ms, request_id,
    agent_name, skill_name, plugin_name, mcp_server_name,
    team_id, department, cost_center, app_entrypoint, terminal_type, app_version,
    request_uid, developer_id, tool, tool_version, tokens_reasoning,
    billing_unit, billing_qty_micros, context_source, cost_usd_derived_micros
)
SELECT
    tenant_id, ts, session_id, user_email, user_account_uuid, organization_id,
    attributes['model'], attributes['query_source'], attributes['speed'], attributes['effort'],
    toUInt64(toFloat64OrZero(attributes['input_tokens'])),
    toUInt64(toFloat64OrZero(attributes['output_tokens'])),
    toUInt64(toFloat64OrZero(attributes['cache_read_tokens'])),
    toUInt64(toFloat64OrZero(attributes['cache_creation_tokens'])),
    if(attributes['cost_usd_micros'] != '',
       toUInt64(toFloat64OrZero(attributes['cost_usd_micros'])),
       toUInt64(round(toFloat64OrZero(attributes['cost_usd']) * 1000000))),
    toUInt32(toFloat64OrZero(attributes['duration_ms'])),
    attributes['request_id'],
    attributes['agent.name'], attributes['skill.name'],
    attributes['plugin.name'], attributes['mcp_server.name'],
    team_id, resource['department'], resource['cost_center'],
    attributes['app.entrypoint'], attributes['terminal.type'], attributes['app.version'],
    event_uid, developer_id, tool, tool_version, tokens_reasoning,
    billing_unit, billing_qty_micros, context_source, cost_usd_derived_micros
FROM tokenomics.event_raw
WHERE event_name = 'claude_code.api_request'
  AND ts >= now() - INTERVAL 80 DAY;

-- Rebuild the rollups for the same window from the corrected facts, then
-- reattach. Delete-then-insert, for the reason above.
DELETE FROM tokenomics.agg_developer_daily WHERE day >= today() - 80;
DELETE FROM tokenomics.agg_team_daily WHERE day >= today() - 80;

INSERT INTO tokenomics.agg_developer_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    developer_id,
    user_email,
    team_id,
    model,
    tool,
    countState(toUInt64(1)),
    sumState(cost_usd_derived_micros),
    sumState(cost_usd_vendor_micros),
    sumState(input_tokens),
    sumState(output_tokens),
    sumState(cache_read_tokens),
    sumState(tokens_reasoning),
    uniqState(session_id)
FROM tokenomics.fact_api_request
WHERE ts >= now() - INTERVAL 80 DAY
GROUP BY tenant_id, day, developer_id, user_email, team_id, model, tool;

INSERT INTO tokenomics.agg_team_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    team_id,
    model,
    tool,
    uniqState(if(developer_id != '', developer_id, user_email)),
    countState(toUInt64(1)),
    uniqState(session_id),
    sumState(cost_usd_derived_micros),
    sumState(input_tokens),
    sumState(output_tokens)
FROM tokenomics.fact_api_request
WHERE ts >= now() - INTERVAL 80 DAY
GROUP BY tenant_id, day, team_id, model, tool;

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

CREATE MATERIALIZED VIEW tokenomics.mv_team_daily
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
