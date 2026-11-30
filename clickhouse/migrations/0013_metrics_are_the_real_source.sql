-- Claude Code reports token and cost figures as metrics, not as events.
--
-- The documented `claude_code.api_request` log event is not emitted by 2.1.234.
-- Observed on a real install: 58 exports, zero api_request records, and the
-- whole of a session's spend arriving as `claude_code.token.usage` and
-- `claude_code.cost.usage`. Every analytical query reads fact_api_request, which
-- only that event feeds, so a real customer saw an empty dashboard while the
-- receiver answered 200 to every export.
--
-- So the metric stream becomes a first-class source and rolls up into the same
-- daily aggregates. The event path is left in place: it is what the vendor
-- documents, older versions do emit it, and nothing here depends on which one
-- arrives.
--
-- If a future version emits BOTH, tokens would be counted twice. There is no
-- way to detect that inside a materialised view, so it is asserted by
-- tests/test_metrics_pipeline.py instead and called out here.

ALTER TABLE tokenomics.metric_raw
    ADD COLUMN IF NOT EXISTS developer_id String DEFAULT '',
    ADD COLUMN IF NOT EXISTS tool LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS tool_version LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS model LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS token_type LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS tokens UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS query_source LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS billing_mode LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS cost_usd_derived_micros UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cost_usd_vendor_micros UInt64 DEFAULT 0;

-- One row per (day, developer, model), summing the token types into the same
-- columns the event path fills. `requests` is deliberately not populated: a
-- metric is a delta over an export interval, not a request, and inventing a
-- count would put a fabricated number beside real ones.
CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_metric_developer_daily
TO tokenomics.agg_developer_daily AS
SELECT
    tenant_id,
    toDate(ts)                                              AS day,
    developer_id,
    user_email,
    team_id,
    model,
    tool,
    countStateIf(toUInt64(1), 0)                            AS requests,
    sumState(if(m.billing_mode = 'subscription', toUInt64(0), m.cost_usd_derived_micros))
                                                            AS cost_usd_derived_micros,
    sumState(m.cost_usd_vendor_micros)                      AS cost_usd_vendor_micros,
    sumState(if(m.token_type = 'input', m.tokens, toUInt64(0)))       AS input_tokens,
    sumState(if(m.token_type = 'output', m.tokens, toUInt64(0)))      AS output_tokens,
    sumState(if(m.token_type = 'cache_read', m.tokens, toUInt64(0)))  AS cache_read_tokens,
    sumState(toUInt64(0))                                   AS tokens_reasoning,
    uniqState(m.session_id)                                 AS sessions,
    sumState(if(m.billing_mode = 'subscription', m.cost_usd_derived_micros, toUInt64(0)))
                                                            AS cost_subscription_micros,
    sumState(if(m.billing_mode = '', m.cost_usd_derived_micros, toUInt64(0)))
                                                            AS cost_unknown_plan_micros
FROM tokenomics.metric_raw AS m
WHERE metric_name IN ('claude_code.token.usage', 'claude_code.cost.usage')
GROUP BY tenant_id, day, developer_id, user_email, team_id, model, tool;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_metric_team_daily
TO tokenomics.agg_team_daily AS
SELECT
    tenant_id,
    toDate(ts)                                              AS day,
    team_id,
    model,
    tool,
    uniqState(if(m.developer_id != '', m.developer_id, user_email)) AS developers,
    countStateIf(toUInt64(1), 0)                            AS requests,
    uniqState(m.session_id)                                 AS sessions,
    sumState(if(m.billing_mode = 'subscription', toUInt64(0), m.cost_usd_derived_micros))
                                                            AS cost_usd_derived_micros,
    sumState(if(m.token_type = 'input', m.tokens, toUInt64(0)))  AS input_tokens,
    sumState(if(m.token_type = 'output', m.tokens, toUInt64(0))) AS output_tokens,
    sumState(if(m.billing_mode = 'subscription', m.cost_usd_derived_micros, toUInt64(0)))
                                                            AS cost_subscription_micros,
    sumState(if(m.billing_mode = '', m.cost_usd_derived_micros, toUInt64(0)))
                                                            AS cost_unknown_plan_micros
FROM tokenomics.metric_raw AS m
WHERE metric_name IN ('claude_code.token.usage', 'claude_code.cost.usage')
GROUP BY tenant_id, day, team_id, model, tool;
