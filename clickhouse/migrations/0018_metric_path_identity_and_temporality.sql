-- Three defects on the metric path, which is the only path a current Claude
-- Code install actually produces. All three are invisible: each yields a
-- plausible number rather than an error.
--
-- 1. Cumulative points were summed as if they were deltas.
--    `metric_raw.is_delta` has been written since the first migration and read
--    by nothing. A developer who sets
--    OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=cumulative -- a
--    documented OTel variable, and the default preference for several SDKs --
--    re-reports the session's running total on every export. Over n exports the
--    session is summed n(n+1)/2 times; a 60-export session reports roughly
--    1,800x its real cost, in plausible integer micros. Now filtered.
--
-- 2. `request_uid` collided between points that differ only by label.
--    The hash covered tenant, session, ts, model, token_type and metric_name --
--    but not query_source, so the `main` and `auxiliary` points of one export
--    shared an identity. The FOCUS view joins on request_uid and double-counted
--    BilledCost; v_request_attributed groups on it and silently dropped a row
--    whenever the two carried equal token counts. The key is now the full
--    sorted attribute map, so any label a vendor adds later discriminates
--    without another migration.
--
-- 3. `context_source` was blank, so nothing downstream could tell a metric row
--    from an event row.
--    That mattered because `requests` was counted as one per fact row, and the
--    metric path emits one row per token type -- four or five rows for a single
--    API request. Every request count, and every cost-per-request derived from
--    it, was inflated by that factor. Stamping the origin lets the rollups
--    count only rows that represent a request. Migration 0013 made the same
--    judgement for the same reason: a metric is a delta over an export
--    interval, not a request, and an honest zero beats a five-fold
--    overstatement presented as fact.

DROP VIEW IF EXISTS tokenomics.mv_metric_fact;

CREATE MATERIALIZED VIEW tokenomics.mv_metric_fact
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
    -- queue silently doubles a day's spend. Determinism was never the problem;
    -- the key being narrower than the grain was.
    toUUID(substring(hex(MD5(uid_key)), 1, 8)
        || '-' || substring(hex(MD5(uid_key)), 9, 4)
        || '-' || substring(hex(MD5(uid_key)), 13, 4)
        || '-' || substring(hex(MD5(uid_key)), 17, 4)
        || '-' || substring(hex(MD5(uid_key)), 21, 12))     AS request_uid,
    developer_id,
    tool,
    tool_version,
    0                                                       AS tokens_reasoning,
    'tokens'                                                AS billing_unit,
    0                                                       AS billing_qty_micros,
    'metric'                                                AS context_source,
    cost_usd_derived_micros,
    billing_mode
FROM (
    SELECT
        *,
        concat(
            tenant_id, '|', session_id, '|', toString(ts), '|', model, '|',
            token_type, '|', metric_name, '|', query_source, '|',
            -- Sorted by key so the same point always hashes the same way,
            -- and complete so a new vendor label cannot reintroduce a
            -- collision without anyone noticing.
            arrayStringConcat(
                arrayMap(k -> concat(k, '=', attributes[k]), arraySort(mapKeys(attributes))),
                '&'
            )
        )                                                   AS uid_key
    FROM tokenomics.metric_raw
    WHERE metric_name IN ('claude_code.token.usage', 'claude_code.cost.usage')
      -- Cumulative points restate a running total. Summing them is not an
      -- approximation, it is a different arithmetic.
      AND is_delta
);
