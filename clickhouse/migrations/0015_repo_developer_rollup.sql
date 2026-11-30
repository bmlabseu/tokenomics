-- Spend per repository, branch and developer, whether or not a PR exists.
--
-- agg_repo_daily groups by repository alone, and the per-PR tables only contain
-- work that reached a pull request. Neither answers the question a lead actually
-- asks first: who is spending what, on which repo, on which branch. Most agent
-- work never touches a PR at all -- a real week here was 100% `repo_only`,
-- across four repositories and a feature branch, with no PR link anywhere.
--
-- A separate table rather than more columns on agg_repo_daily: an
-- AggregatingMergeTree's ORDER BY is its identity, so adding grouping keys to
-- the existing one would mean rebuilding it and silently changing what every
-- existing row means.
CREATE TABLE IF NOT EXISTS tokenomics.agg_repo_developer_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    repo_key            String,
    -- Kept out of agg_repo_daily deliberately: branch is high cardinality and
    -- most repo-level questions do not want it, but "was this on main or on a
    -- feature branch" is exactly what distinguishes exploratory work from
    -- delivery.
    branch              String,
    developer_id        String,
    user_email          SimpleAggregateFunction(any, String),
    model               LowCardinality(String),

    sessions            AggregateFunction(uniq, String),
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64),
    cache_read_tokens   AggregateFunction(sum, UInt64),
    -- Whether any of it reached a pull request, so the page can show the split
    -- rather than implying everything is unattributed work.
    pull_requests       AggregateFunction(uniq, UInt32)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, repo_key, branch, developer_id, model)
TTL day + INTERVAL 1095 DAY;
