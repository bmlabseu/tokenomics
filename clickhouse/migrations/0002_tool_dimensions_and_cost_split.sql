-- Multi-tool dimensions, a per-row identity, and the split between our derived
-- cost and the vendor's.

ALTER TABLE tokenomics.event_raw
    ADD COLUMN IF NOT EXISTS tool             LowCardinality(String) DEFAULT 'claude_code',
    ADD COLUMN IF NOT EXISTS tool_version     LowCardinality(String) DEFAULT '',
    -- Resolved by the writer against the identity tables. Empty until then;
    -- queries fall back to user_email so an unresolved fleet is not invisible.
    ADD COLUMN IF NOT EXISTS developer_id     String DEFAULT '',
    ADD COLUMN IF NOT EXISTS tokens_reasoning UInt64 DEFAULT 0,
    -- Copilot sells premium requests, not tokens. A token-only schema cannot
    -- represent it, and a cost derived from zero tokens would read as free.
    ADD COLUMN IF NOT EXISTS billing_unit     LowCardinality(String) DEFAULT 'token',
    -- Micros because premium requests are billed in fractions (0.25x, 10x).
    ADD COLUMN IF NOT EXISTS billing_qty_micros UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS context_source   LowCardinality(String) DEFAULT '',
    -- Our number, from our dated pricing table. Cannot be computed in a
    -- materialised view (the prices live in Postgres), so the writer fills it.
    ADD COLUMN IF NOT EXISTS cost_usd_derived_micros UInt64 DEFAULT 0,
    -- Row identity. v_request_attributed groups on it to guarantee one row per
    -- request when a session links to more than one PR at the same instant.
    ADD COLUMN IF NOT EXISTS event_uid        UUID DEFAULT generateUUIDv4();

-- Without this, existing parts would recompute generateUUIDv4() on every read
-- and the identity would not be stable.
ALTER TABLE tokenomics.event_raw MATERIALIZE COLUMN event_uid;

ALTER TABLE tokenomics.fact_api_request
    -- Claude Code's cost_usd is a client-side estimate from a price table baked
    -- into the binary. Reconciliation input only, never the displayed figure.
    RENAME COLUMN cost_usd_micros TO cost_usd_vendor_micros;

ALTER TABLE tokenomics.fact_api_request
    ADD COLUMN IF NOT EXISTS request_uid      UUID DEFAULT generateUUIDv4(),
    ADD COLUMN IF NOT EXISTS developer_id     String DEFAULT '',
    ADD COLUMN IF NOT EXISTS tool             LowCardinality(String) DEFAULT 'claude_code',
    ADD COLUMN IF NOT EXISTS tool_version     LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS tokens_reasoning UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS billing_unit     LowCardinality(String) DEFAULT 'token',
    ADD COLUMN IF NOT EXISTS billing_qty_micros UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS context_source   LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS cost_usd_derived_micros UInt64 DEFAULT 0;

ALTER TABLE tokenomics.fact_api_request MATERIALIZE COLUMN request_uid;

-- The developer rollup reads the renamed column, so it is rebuilt in 0005. It
-- is dropped here because an MV whose stored query names a renamed column
-- fails every insert into its source table.
DROP VIEW IF EXISTS tokenomics.mv_developer_daily;

-- A materialised view cannot be ALTERed. Recreating it under the same name
-- loses rows inserted between the DROP and the CREATE; backfill that window
-- from event_raw (it is the reprocessing source for exactly this reason).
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
    toUInt64OrZero(attributes['input_tokens'])             AS input_tokens,
    toUInt64OrZero(attributes['output_tokens'])            AS output_tokens,
    toUInt64OrZero(attributes['cache_read_tokens'])        AS cache_read_tokens,
    toUInt64OrZero(attributes['cache_creation_tokens'])    AS cache_creation_tokens,
    tokens_reasoning,
    billing_unit,
    billing_qty_micros,
    context_source,
    -- The CLI emits both cost_usd (float) and cost_usd_micros (integer).
    -- Prefer the integer; fall back only when it is absent.
    if(attributes['cost_usd_micros'] != '',
       toUInt64OrZero(attributes['cost_usd_micros']),
       toUInt64(round(toFloat64OrZero(attributes['cost_usd']) * 1000000)))
                                                           AS cost_usd_vendor_micros,
    cost_usd_derived_micros,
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
