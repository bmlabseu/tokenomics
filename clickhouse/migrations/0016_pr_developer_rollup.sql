-- Per-PR detail: who worked on it, with what, and how it was paid for.
--
-- agg_pr_daily groups by pull request alone, so the page can say what a PR cost
-- but not who spent it or on which model -- the two things anyone looking at a
-- PR actually wants. And without billing_mode it cannot separate money that was
-- invoiced from usage a seat already covered, which is the difference between
-- "this PR cost $12" and "this PR would have cost $12 on the API".
--
-- billing_mode is threaded through v_request_attributed rather than re-joined:
-- every rollup downstream reads that view, and a second join per consumer is
-- how the metric path came to be forgotten by four of them.
DROP VIEW IF EXISTS tokenomics.v_request_attributed;

CREATE VIEW tokenomics.v_request_attributed AS SELECT request_uid, tenant_id, ts, session_id, developer_id, user_email, team_id, model, billing_mode, cost_usd_derived_micros, cost_usd_vendor_micros, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, branch, argMax(pr_number, link_confidence) AS pr_number, argMax(link_method, link_confidence) AS method, greatest(max(link_confidence), 0) AS confidence, if(session_repo_key = '', argMax(link_repo_key, link_confidence), session_repo_key) AS repo_key, multiIf(method = 'commit_sha', 'commit_exact', method = 'branch', 'branch_inferred', method = 'file_overlap', 'file_weak', repo_key != '', 'repo_only', 'unattributed') AS attribution FROM (SELECT f.request_uid AS request_uid, f.tenant_id AS tenant_id, f.ts AS ts, f.session_id AS session_id, f.developer_id AS developer_id, f.user_email AS user_email, f.team_id AS team_id, f.model AS model, f.billing_mode AS billing_mode, f.cost_usd_derived_micros AS cost_usd_derived_micros, f.cost_usd_vendor_micros AS cost_usd_vendor_micros, f.input_tokens AS input_tokens, f.output_tokens AS output_tokens, f.cache_read_tokens AS cache_read_tokens, f.cache_creation_tokens AS cache_creation_tokens, si.repo_key AS session_repo_key, si.branch AS branch, (f.ts >= pl.window_start) AND (f.ts <= pl.window_end) AS in_window, if(in_window, pl.pr_number, 0) AS pr_number, if(in_window, pl.repo_key, '') AS link_repo_key, if(in_window, pl.method, '') AS link_method, if(in_window, pl.confidence, -1) AS link_confidence FROM tokenomics.fact_api_request AS f ASOF LEFT JOIN (SELECT tenant_id, session_id, repo_key, branch, valid_from FROM tokenomics.session_interval FINAL) AS si ON (f.tenant_id = si.tenant_id) AND (f.session_id = si.session_id) AND (f.ts >= si.valid_from) LEFT JOIN (SELECT tenant_id, session_id, pr_number, repo_key, method, confidence, window_start, window_end FROM tokenomics.session_pr_link FINAL) AS pl ON (f.tenant_id = pl.tenant_id) AND (f.session_id = pl.session_id)) GROUP BY request_uid, tenant_id, ts, session_id, developer_id, user_email, team_id, model, billing_mode, cost_usd_derived_micros, cost_usd_vendor_micros, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, session_repo_key, branch;


CREATE TABLE IF NOT EXISTS tokenomics.agg_pr_developer_daily
(
    tenant_id           LowCardinality(String),
    day                 Date,
    repo_key            String,
    pr_number           UInt32,
    branch              String,
    developer_id        String,
    user_email          SimpleAggregateFunction(any, String),
    model               LowCardinality(String),

    sessions            AggregateFunction(uniq, String),
    requests            AggregateFunction(count, UInt64),
    cost_usd_derived_micros AggregateFunction(sum, UInt64),
    -- Split at write time so a page can show "billed" and "a seat covered this"
    -- side by side without every query repeating the CASE.
    cost_metered_micros AggregateFunction(sum, UInt64),
    cost_seat_micros    AggregateFunction(sum, UInt64),
    input_tokens        AggregateFunction(sum, UInt64),
    output_tokens       AggregateFunction(sum, UInt64),
    cache_read_tokens   AggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (tenant_id, day, repo_key, pr_number, developer_id, model)
TTL day + INTERVAL 1095 DAY;

-- The same split for repositories, so both pages answer the question the same
-- way. Columns rather than a new table: the grouping keys are unchanged.
ALTER TABLE tokenomics.agg_repo_developer_daily
    ADD COLUMN IF NOT EXISTS cost_metered_micros AggregateFunction(sum, UInt64),
    ADD COLUMN IF NOT EXISTS cost_seat_micros AggregateFunction(sum, UInt64);
