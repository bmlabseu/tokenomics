-- Agent-side repo/PR linkage, declared not inferred.
--
-- `docs/subject-model.md`'s ASOF join (`v_request_attributed`) is how a person
-- row gets a repo and a pull request: nothing on `fact_api_request` names one
-- directly, so the join reconstructs it from git context the hook captured
-- separately. A production agent has no laptop, no working directory and no
-- hook -- there is nothing to ASOF-join against -- so the only honest way for
-- an agent request to carry a repo or PR is for whoever ran it to say so, the
-- same way `agent_service`/`owning_team` are said, not inferred (0024).
--
-- `repo_key`/`pr_number` are therefore added to `fact_api_request` as plain
-- columns, stamped ONLY by the agent-spend writer
-- (`connectors.agent_spend.COLUMNS`/`_row`) from `AgentSpendRow.repo_key`/
-- `pr_number` (`connectors/migrations/0005`), which the LiteLLM poller fills
-- from `tokenomics.repo_key`/`tokenomics.pr_number` request-metadata tags
-- (`connectors.litellm.dimensions`), normalised server-side with
-- `vcs.matching.normalize_repo_key` -- there is no second normaliser.
--
-- Person rows are NEVER stamped here and stay ''/0: their repo attribution is
-- and remains the ASOF join in `v_request_attributed`, computed at read time
-- from session git context. Widening this to person rows would give a laptop
-- session two disagreeing sources of truth for the same fact.
--
-- `repo_key = ''` is not "no data" to a reader of `agg_agent_repo_daily`; it
-- is the reserved `__unallocated__` bucket (invariant 11, the same vocabulary
-- `connectors.litellm.UNALLOCATED` already uses for a subject with no
-- declared owner) -- a row stating "measured, no attributing link", assembled
-- by `analytics.queries.spend_flow`, not a guess made up at query time.
ALTER TABLE tokenomics.fact_api_request
    ADD COLUMN IF NOT EXISTS repo_key   String DEFAULT '',
    ADD COLUMN IF NOT EXISTS pr_number  UInt32 DEFAULT 0;

-- Agent spend by repository and pull request, the agent-side counterpart to
-- `agg_repo_developer_daily`. No `branch`, `developer_id` or `user_email`
-- columns -- an agent request has none of those (0024) -- and no
-- `min_group_size`-shaped floor anywhere near it or its reader
-- (`analytics.queries.spend_flow`'s agent block): agent spend is not personal
-- data and a service name is declared, not inferred, so there is no
-- confidence ladder to floor (docs/subject-model.md, "Privacy controls apply
-- to the person side only").
--
-- Sole producer is `analytics.tasks.rebuild`'s scheduled DELETE-then-INSERT,
-- exactly like every other table in its `TABLES` dict (0017's "one producer
-- per rollup" rule) -- no materialised view feeds this table either.
CREATE TABLE IF NOT EXISTS tokenomics.agg_agent_repo_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    agent_service       LowCardinality(String),
    repo_key            String,
    pr_number           UInt32,
    model               LowCardinality(String),
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, agent_service, repo_key, pr_number, model)
TTL day + INTERVAL 1095 DAY;
