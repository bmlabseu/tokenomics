-- A retracted link must be retracted here too.
--
-- session_pr_link is a ReplacingMergeTree keyed on (tenant, session, PR), so a
-- narrowed window replaces the old row -- but a link that Postgres deleted has
-- nothing to replace it, and the view's argMax keeps choosing it. A tombstone
-- is a normal row with deleted = 1 and a newer updated_at: it wins the replace,
-- and the view drops it. Rows, not mutations: ALTER TABLE ... DELETE is
-- asynchronous and rewrites parts, and link_pull_request runs on every webhook.

ALTER TABLE tokenomics.session_pr_link
    ADD COLUMN IF NOT EXISTS deleted UInt8 DEFAULT 0;

DROP VIEW IF EXISTS tokenomics.v_request_attributed;

CREATE VIEW tokenomics.v_request_attributed AS SELECT request_uid, tenant_id, ts, session_id, developer_id, user_email, team_id, model, billing_mode, cost_usd_derived_micros, cost_usd_vendor_micros, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, branch, argMax(pr_number, link_confidence) AS pr_number, argMax(link_method, link_confidence) AS method, greatest(max(link_confidence), 0) AS confidence, if(session_repo_key = '', argMax(link_repo_key, link_confidence), session_repo_key) AS repo_key, multiIf(method = 'commit_sha', 'commit_exact', method = 'branch', 'branch_inferred', method = 'file_overlap', 'file_weak', repo_key != '', 'repo_only', 'unattributed') AS attribution FROM (SELECT f.request_uid AS request_uid, f.tenant_id AS tenant_id, f.ts AS ts, f.session_id AS session_id, f.developer_id AS developer_id, f.user_email AS user_email, f.team_id AS team_id, f.model AS model, f.billing_mode AS billing_mode, f.cost_usd_derived_micros AS cost_usd_derived_micros, f.cost_usd_vendor_micros AS cost_usd_vendor_micros, f.input_tokens AS input_tokens, f.output_tokens AS output_tokens, f.cache_read_tokens AS cache_read_tokens, f.cache_creation_tokens AS cache_creation_tokens, si.repo_key AS session_repo_key, si.branch AS branch, (f.ts >= pl.window_start) AND (f.ts <= pl.window_end) AS in_window, if(in_window, pl.pr_number, 0) AS pr_number, if(in_window, pl.repo_key, '') AS link_repo_key, if(in_window, pl.method, '') AS link_method, if(in_window, pl.confidence, -1) AS link_confidence FROM tokenomics.fact_api_request AS f ASOF LEFT JOIN (SELECT tenant_id, session_id, repo_key, branch, valid_from FROM tokenomics.session_interval FINAL) AS si ON (f.tenant_id = si.tenant_id) AND (f.session_id = si.session_id) AND (f.ts >= si.valid_from) LEFT JOIN (SELECT tenant_id, session_id, pr_number, repo_key, method, confidence, window_start, window_end FROM tokenomics.session_pr_link FINAL WHERE deleted = 0) AS pl ON (f.tenant_id = pl.tenant_id) AND (f.session_id = pl.session_id)) GROUP BY request_uid, tenant_id, ts, session_id, developer_id, user_email, team_id, model, billing_mode, cost_usd_derived_micros, cost_usd_vendor_micros, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, session_repo_key, branch;
