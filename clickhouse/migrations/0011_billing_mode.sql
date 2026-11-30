-- Whether a figure is money that actually moved.
--
-- A seat plan has already paid for the tokens: pricing them yields a comparison
-- figure, not an invoice line. Folding that into metered spend produces a total
-- that matches no invoice, and dropping it makes "is this seat being used"
-- unanswerable. So the mode travels with the fact and the split happens in SQL.
--
-- Stamped at ingestion rather than joined at query time. A plan changes, and a
-- row must record what was true when the money was or was not spent; joining
-- today's plan onto last quarter's facts would silently restate a closed period.
--
-- Empty string means unknown, which the rollups bin rather than guess at.

ALTER TABLE tokenomics.event_raw
    ADD COLUMN IF NOT EXISTS billing_mode LowCardinality(String) DEFAULT '';

ALTER TABLE tokenomics.fact_api_request
    ADD COLUMN IF NOT EXISTS billing_mode LowCardinality(String) DEFAULT '';

-- The rollups hanging off fact_api_request are AggregatingMergeTree fed by
-- materialised views, so re-inserting a fact row fires them again while a
-- DELETE retracts nothing. Detaching them for the rebuild is what stops every
-- backfilled day being counted twice -- an error that is invisible because the
-- doubled totals still look like plausible money.
DROP VIEW IF EXISTS tokenomics.mv_developer_daily;
DROP VIEW IF EXISTS tokenomics.mv_team_daily;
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
    -- toFloat64OrZero, not toUInt64OrZero: OTLP renders a number as either
    -- int_value or double_value, and the second spelling parses to zero. See
    -- migration 0010.
    toUInt64(toFloat64OrZero(attributes['input_tokens']))          AS input_tokens,
    toUInt64(toFloat64OrZero(attributes['output_tokens']))         AS output_tokens,
    toUInt64(toFloat64OrZero(attributes['cache_read_tokens']))     AS cache_read_tokens,
    toUInt64(toFloat64OrZero(attributes['cache_creation_tokens'])) AS cache_creation_tokens,
    tokens_reasoning,
    billing_unit,
    billing_qty_micros,
    context_source,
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
    attributes['app.version']                              AS app_version,
    billing_mode
FROM tokenomics.event_raw
WHERE event_name = 'claude_code.api_request';

-- Backfill bounded to what the source can reproduce: event_raw keeps 90 days
-- and fact_api_request keeps 400, so a blanket rebuild would destroy 310 days
-- of facts that no longer have a source row.
DELETE FROM tokenomics.fact_api_request WHERE ts >= now() - INTERVAL 80 DAY;

INSERT INTO tokenomics.fact_api_request (
    tenant_id, ts, session_id, user_email, user_account_uuid, organization_id,
    model, query_source, speed, effort,
    input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
    cost_usd_vendor_micros, duration_ms, request_id,
    agent_name, skill_name, plugin_name, mcp_server_name,
    team_id, department, cost_center, app_entrypoint, terminal_type, app_version,
    request_uid, developer_id, tool, tool_version, tokens_reasoning,
    billing_unit, billing_qty_micros, context_source, cost_usd_derived_micros,
    billing_mode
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
    billing_unit, billing_qty_micros, context_source, cost_usd_derived_micros,
    billing_mode
FROM tokenomics.event_raw
WHERE event_name = 'claude_code.api_request'
  AND ts >= now() - INTERVAL 80 DAY;

-- Seat-covered spend is a column of its own on the developer rollup, so a
-- reader can see both "what this cost" and "what we would have paid for it".
ALTER TABLE tokenomics.agg_developer_daily
    ADD COLUMN IF NOT EXISTS cost_subscription_micros AggregateFunction(sum, UInt64);
ALTER TABLE tokenomics.agg_team_daily
    ADD COLUMN IF NOT EXISTS cost_subscription_micros AggregateFunction(sum, UInt64);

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
    sumState(if(f.billing_mode = 'subscription', toUInt64(0), f.cost_usd_derived_micros)),
    sumState(f.cost_usd_vendor_micros),
    sumState(f.input_tokens),
    sumState(f.output_tokens),
    sumState(f.cache_read_tokens),
    sumState(f.tokens_reasoning),
    uniqState(f.session_id),
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0)))
FROM tokenomics.fact_api_request AS f
WHERE ts >= now() - INTERVAL 80 DAY
GROUP BY tenant_id, day, developer_id, user_email, team_id, model, tool;

INSERT INTO tokenomics.agg_team_daily
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    team_id,
    model,
    tool,
    uniqState(if(f.developer_id != '', developer_id, user_email)),
    countState(toUInt64(1)),
    uniqState(f.session_id),
    sumState(if(f.billing_mode = 'subscription', toUInt64(0), f.cost_usd_derived_micros)),
    sumState(f.input_tokens),
    sumState(f.output_tokens),
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0)))
FROM tokenomics.fact_api_request AS f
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
    -- The headline cost column is metered money only. Seat-covered usage is
    -- real usage but it is not on any invoice, so summing the two would give a
    -- total that reconciles against nothing.
    sumState(if(f.billing_mode = 'subscription', toUInt64(0), f.cost_usd_derived_micros))
                                        AS cost_usd_derived_micros,
    sumState(f.cost_usd_vendor_micros)    AS cost_usd_vendor_micros,
    sumState(f.input_tokens)              AS input_tokens,
    sumState(f.output_tokens)             AS output_tokens,
    sumState(f.cache_read_tokens)         AS cache_read_tokens,
    sumState(f.tokens_reasoning)          AS tokens_reasoning,
    uniqState(f.session_id)               AS sessions,
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0)))
                                        AS cost_subscription_micros
FROM tokenomics.fact_api_request AS f
GROUP BY tenant_id, day, developer_id, user_email, team_id, model, tool;

CREATE MATERIALIZED VIEW tokenomics.mv_team_daily
TO tokenomics.agg_team_daily AS
SELECT
    tenant_id,
    toDate(ts)                          AS day,
    team_id,
    model,
    tool,
    uniqState(if(f.developer_id != '', developer_id, user_email)) AS developers,
    countState(toUInt64(1))             AS requests,
    uniqState(f.session_id)               AS sessions,
    sumState(if(f.billing_mode = 'subscription', toUInt64(0), f.cost_usd_derived_micros))
                                        AS cost_usd_derived_micros,
    sumState(f.input_tokens)              AS input_tokens,
    sumState(f.output_tokens)             AS output_tokens,
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0)))
                                        AS cost_subscription_micros
FROM tokenomics.fact_api_request AS f
GROUP BY tenant_id, day, team_id, model, tool;
