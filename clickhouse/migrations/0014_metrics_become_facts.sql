-- Metrics become facts, so everything downstream works unchanged.
--
-- 0013 taught the developer and team rollups to read metric_raw, which fixed
-- those two panels and nothing else. Coverage, per-repo, per-PR and the FOCUS
-- export all read v_request_attributed, which reads fact_api_request -- so on a
-- real install (metrics only, no api_request event) the overview showed $0.00
-- while 2,000 metric rows and five sessions sat in the database.
--
-- Teaching each consumer about a second source would mean a union in every
-- query and a new one forgotten every time someone adds a panel. Writing the
-- facts instead means the session-interval ASOF join, the PR ladder, coverage
-- and FOCUS all keep working with no knowledge that metrics exist.
--
-- What is deliberately NOT reconstructed is a request count. A metric is a
-- delta over an export interval, not a request; `requests` therefore counts
-- metric points on this path and is meaningless. It is left to the event path
-- rather than fabricated, because a made-up count sitting beside real money is
-- worse than an absent one.

DROP VIEW IF EXISTS tokenomics.mv_metric_developer_daily;
DROP VIEW IF EXISTS tokenomics.mv_metric_team_daily;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_metric_fact
TO tokenomics.fact_api_request AS
SELECT
    tenant_id,
    ts,
    session_id,
    user_email,
    ''                                                      AS user_account_uuid,
    attributes['organization.id']                           AS organization_id,
    model,
    query_source,
    ''                                                      AS speed,
    attributes['effort']                                    AS effort,
    -- One metric point carries one token type. Splitting it across the columns
    -- keeps the fact table's shape identical to the event path's, so nothing
    -- downstream has to branch on where a row came from.
    if(token_type = 'input', tokens, 0)                     AS input_tokens,
    if(token_type = 'output', tokens, 0)                    AS output_tokens,
    if(token_type = 'cache_read', tokens, 0)                AS cache_read_tokens,
    if(token_type = 'cache_creation', tokens, 0)            AS cache_creation_tokens,
    cost_usd_vendor_micros,
    0                                                       AS duration_ms,
    ''                                                      AS request_id,
    ''                                                      AS agent_name,
    attributes['skill.name']                                AS skill_name,
    attributes['plugin.name']                               AS plugin_name,
    attributes['mcp_server.name']                           AS mcp_server_name,
    team_id,
    resource['department']                                  AS department,
    resource['cost_center']                                 AS cost_center,
    attributes['app.entrypoint']                            AS app_entrypoint,
    attributes['terminal.type']                             AS terminal_type,
    tool_version                                            AS app_version,
    -- Deterministic rather than generateUUIDv4(): a replayed metric stream must
    -- produce the same row identity, or a reconciliation that re-reads the
    -- queue silently doubles a day's spend.
    toUUID(substring(hex(MD5(concat(
        tenant_id, session_id, toString(ts), model, token_type, metric_name
    ))), 1, 8) || '-' || substring(hex(MD5(concat(
        tenant_id, session_id, toString(ts), model, token_type, metric_name
    ))), 9, 4) || '-' || substring(hex(MD5(concat(
        tenant_id, session_id, toString(ts), model, token_type, metric_name
    ))), 13, 4) || '-' || substring(hex(MD5(concat(
        tenant_id, session_id, toString(ts), model, token_type, metric_name
    ))), 17, 4) || '-' || substring(hex(MD5(concat(
        tenant_id, session_id, toString(ts), model, token_type, metric_name
    ))), 21, 12))                                           AS request_uid,
    developer_id,
    tool,
    tool_version,
    0                                                       AS tokens_reasoning,
    'tokens'                                                AS billing_unit,
    0                                                       AS billing_qty_micros,
    ''                                                      AS context_source,
    cost_usd_derived_micros,
    billing_mode
FROM tokenomics.metric_raw
WHERE metric_name IN ('claude_code.token.usage', 'claude_code.cost.usage');
