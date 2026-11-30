-- Unknown is not metered, and a plan discovered late must reach old rows.
--
-- Two defects in 0011, both of which reported money that was never billed:
--
-- 1. `if(billing_mode = 'subscription', ...)` put the empty string in the
--    metered column, so "we do not know how this was paid for" was reported as
--    "this was billed". Unknown now gets its own column. It stays inside the
--    headline cost, because absent better information our best estimate of a
--    charge is that it was charged -- but it is visible, so the uncertainty can
--    be surfaced the way attribution coverage is, instead of hiding inside a
--    number someone budgets from.
--
-- 2. Stamping the mode at ingestion is right for a plan that CHANGES -- last
--    quarter's facts must not be restated by this quarter's plan. It is wrong
--    for a plan that is DISCOVERED, which is the normal case: telemetry is
--    installed first and the Admin API connector is connected later, so every
--    row before that connection is permanently unknown. The restatement task
--    fills unknowns only and never overwrites a known value, which keeps
--    discovery retroactive and change not.

ALTER TABLE tokenomics.agg_developer_daily
    ADD COLUMN IF NOT EXISTS cost_unknown_plan_micros AggregateFunction(sum, UInt64);
ALTER TABLE tokenomics.agg_team_daily
    ADD COLUMN IF NOT EXISTS cost_unknown_plan_micros AggregateFunction(sum, UInt64);

DROP VIEW IF EXISTS tokenomics.mv_developer_daily;
DROP VIEW IF EXISTS tokenomics.mv_team_daily;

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
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0))),
    sumState(if(f.billing_mode = '', f.cost_usd_derived_micros, toUInt64(0)))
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
    uniqState(if(f.developer_id != '', f.developer_id, user_email)),
    countState(toUInt64(1)),
    uniqState(f.session_id),
    sumState(if(f.billing_mode = 'subscription', toUInt64(0), f.cost_usd_derived_micros)),
    sumState(f.input_tokens),
    sumState(f.output_tokens),
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0))),
    sumState(if(f.billing_mode = '', f.cost_usd_derived_micros, toUInt64(0)))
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
    sumState(if(f.billing_mode = 'subscription', toUInt64(0), f.cost_usd_derived_micros))
                                        AS cost_usd_derived_micros,
    sumState(f.cost_usd_vendor_micros)  AS cost_usd_vendor_micros,
    sumState(f.input_tokens)            AS input_tokens,
    sumState(f.output_tokens)           AS output_tokens,
    sumState(f.cache_read_tokens)       AS cache_read_tokens,
    sumState(f.tokens_reasoning)        AS tokens_reasoning,
    uniqState(f.session_id)             AS sessions,
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0)))
                                        AS cost_subscription_micros,
    sumState(if(f.billing_mode = '', f.cost_usd_derived_micros, toUInt64(0)))
                                        AS cost_unknown_plan_micros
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
    uniqState(if(f.developer_id != '', f.developer_id, user_email)) AS developers,
    countState(toUInt64(1))             AS requests,
    uniqState(f.session_id)             AS sessions,
    sumState(if(f.billing_mode = 'subscription', toUInt64(0), f.cost_usd_derived_micros))
                                        AS cost_usd_derived_micros,
    sumState(f.input_tokens)            AS input_tokens,
    sumState(f.output_tokens)           AS output_tokens,
    sumState(if(f.billing_mode = 'subscription', f.cost_usd_derived_micros, toUInt64(0)))
                                        AS cost_subscription_micros,
    sumState(if(f.billing_mode = '', f.cost_usd_derived_micros, toUInt64(0)))
                                        AS cost_unknown_plan_micros
FROM tokenomics.fact_api_request AS f
GROUP BY tenant_id, day, team_id, model, tool;
