-- Production-agent spend lands in the fact store, on the doc's design.
--
-- `docs/subject-model.md` specifies one physical fact table with a
-- `subject_type` discriminator (`person` | `agent`) rather than a parallel
-- table, because a null column costs almost nothing in a columnar store and a
-- second physical table would mean a JOIN on the one query that is the
-- headline feature -- the org-wide rollup. That is the design followed here.
--
-- Decision recorded per this migration's brief: extend `fact_api_request`
-- rather than introduce `fact_agent_spend`. `fact_api_request`'s ORDER BY
-- (tenant_id, toDate(ts), session_id, ts) does not change -- an agent row's
-- `session_id` is simply empty, the same way a person row's `agent_service`
-- is simply empty -- so this is `ALTER TABLE ... ADD COLUMN` throughout, the
-- cheap case 0019/0021 also relied on (widening a WHERE clause or adding a
-- column with a default), never a table rewrite. `fact_agent_spend` was
-- rejected: it would need its own copy of every metric-envelope convention
-- and its own entry in every "does this go through TenantQuery" review, for
-- no query-time benefit `subject_type` does not already give for free.
--
-- Person-side suppression (`min_group_size`, the individual-reporting floor)
-- does not apply to the agent columns added here, and must not: agent spend
-- has no GDPR dimension (docs/subject-model.md, "Privacy controls apply to
-- the person side only"). `analytics.agents.agent_summary` enforces that by
-- construction -- it has no `min_group` parameter at all, not a floor set to 1.

ALTER TABLE tokenomics.fact_api_request
    ADD COLUMN IF NOT EXISTS subject_type      LowCardinality(String) DEFAULT 'person',
    ADD COLUMN IF NOT EXISTS agent_service      LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS agent_environment  LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS owning_team        LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS customer           String DEFAULT '';

-- `subject_type` is a constant default ('person'), not a random one like
-- request_uid's was in 0002 -- every existing part answers it correctly at
-- read time without a MATERIALIZE pass, so none is needed here.

-- 0017 ("rollups have one producer") deliberately killed the
-- fact_api_request -> agg_developer_daily / agg_team_daily materialised
-- views: a second producer next to `analytics.tasks.rebuild`'s scheduled
-- DELETE-then-INSERT double-counts every day both touch, which is exactly
-- the bug 0017 fixed. `agg_agent_daily` below follows the same rule from
-- day one -- no materialised view feeds it, and it is populated by
-- `analytics.tasks.rebuild` the same way the other eight tables in its
-- `TABLES` dict are, so there is exactly one producer for every rollup in
-- this schema, not eight-and-a-half. The `person`/`agent` split itself
-- lives in `rebuild`'s SQL (an added `AND subject_type = '...'`), not here.
CREATE TABLE IF NOT EXISTS tokenomics.agg_agent_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    agent_service       LowCardinality(String),
    agent_environment   LowCardinality(String),
    owning_team         LowCardinality(String),
    model               LowCardinality(String),
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros AggregateFunction(sum, UInt64),
    cost_usd_vendor_micros  AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64),
    customers           AggregateFunction(uniq, String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, agent_service, agent_environment, owning_team, model)
TTL day + INTERVAL 1095 DAY;
