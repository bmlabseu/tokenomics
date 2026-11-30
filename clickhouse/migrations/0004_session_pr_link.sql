-- The resolved session -> PR link, mirrored from Postgres (vcs.matching builds
-- it with a three-rung confidence ladder and clamps the window). Attributing
-- through branch_pr instead threw the exact rung away: a commit-matched session
-- could only ever be reported as branch_inferred.

CREATE TABLE IF NOT EXISTS tokenomics.session_pr_link
(
    tenant_id           LowCardinality(String),
    session_id          String,
    pr_number           UInt32,
    repo_key            String,
    -- commit_sha | branch | file_overlap
    method              LowCardinality(String),
    confidence          Float32,
    -- The slice of the session that belongs to this PR, already clamped to the
    -- PR's lifetime upstream. Cost is placed inside this window, not over the
    -- whole session, or a session touching three branches bills all three.
    window_start        DateTime64(3),
    window_end          DateTime64(3),
    updated_at          DateTime DEFAULT now()
)
-- Keyed without window_start: matching.py keeps exactly one link per
-- (session, PR), so re-mirroring a narrowed window replaces the old row
-- instead of leaving a second one to double-count.
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, session_id, pr_number);

DROP VIEW IF EXISTS tokenomics.v_request_attributed;

CREATE VIEW tokenomics.v_request_attributed AS
SELECT
    request_uid,
    tenant_id,
    ts,
    session_id,
    developer_id,
    user_email,
    team_id,
    model,
    cost_usd_derived_micros,
    cost_usd_vendor_micros,
    input_tokens,
    output_tokens,
    cache_read_tokens,
    cache_creation_tokens,
    branch,
    argMax(pr_number, link_confidence)                  AS pr_number,
    argMax(link_method, link_confidence)                AS method,
    greatest(max(link_confidence), 0)                   AS confidence,
    if(session_repo_key = '', argMax(link_repo_key, link_confidence), session_repo_key) AS repo_key,
    -- Surfaced to the UI, never hidden. "This PR cost EUR 47" and "this PR
    -- probably cost EUR 47" are different claims.
    multiIf(
        method = 'commit_sha',   'commit_exact',
        method = 'branch',       'branch_inferred',
        method = 'file_overlap', 'file_weak',
        repo_key != '',          'repo_only',
        'unattributed'
    ) AS attribution
FROM
(
    SELECT
        f.request_uid              AS request_uid,
        f.tenant_id                AS tenant_id,
        f.ts                       AS ts,
        f.session_id               AS session_id,
        f.developer_id             AS developer_id,
        f.user_email               AS user_email,
        f.team_id                  AS team_id,
        f.model                    AS model,
        f.cost_usd_derived_micros  AS cost_usd_derived_micros,
        f.cost_usd_vendor_micros   AS cost_usd_vendor_micros,
        f.input_tokens             AS input_tokens,
        f.output_tokens            AS output_tokens,
        f.cache_read_tokens        AS cache_read_tokens,
        f.cache_creation_tokens    AS cache_creation_tokens,
        si.repo_key                AS session_repo_key,
        si.branch                  AS branch,
        -- The window bounds cannot live in the ON clause: outside ASOF,
        -- ClickHouse rejects a join condition comparing a left and a right
        -- column. Masking here is equivalent and keeps LEFT semantics, so a
        -- request outside every window still produces its unattributed row.
        f.ts BETWEEN pl.window_start AND pl.window_end AS in_window,
        if(in_window, pl.pr_number, 0)          AS pr_number,
        if(in_window, pl.repo_key, '')          AS link_repo_key,
        if(in_window, pl.method, '')            AS link_method,
        -- Below any real confidence, so argMax never picks a link that does not
        -- cover this request.
        if(in_window, pl.confidence, -1)        AS link_confidence
    FROM tokenomics.fact_api_request AS f
    -- Places the request on the session timeline: the most recent interval that
    -- had already started is the branch this session was on when it was billed.
    ASOF LEFT JOIN
    (
        SELECT tenant_id, session_id, repo_key, branch, valid_from
        FROM tokenomics.session_interval FINAL
    ) AS si
        ON f.tenant_id = si.tenant_id
       AND f.session_id = si.session_id
       AND f.ts >= si.valid_from
    LEFT JOIN
    (
        SELECT tenant_id, session_id, pr_number, repo_key, method, confidence,
               window_start, window_end
        FROM tokenomics.session_pr_link FINAL
    ) AS pl
        ON f.tenant_id = pl.tenant_id
       AND f.session_id = pl.session_id
)
-- One row per request, whatever the join produced. Two links can cover the same
-- instant (a commit match spanning the session plus a branch match on a slice);
-- the stronger rung wins and the cost is counted once.
GROUP BY
    request_uid, tenant_id, ts, session_id, developer_id, user_email, team_id,
    model, cost_usd_derived_micros, cost_usd_vendor_micros, input_tokens,
    output_tokens, cache_read_tokens, cache_creation_tokens,
    session_repo_key, branch;
