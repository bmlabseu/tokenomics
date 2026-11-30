-- The rules engine's analytical surface.
--
-- Two things land here. First, which ruleset version produced a pull request's
-- links, so a reported number can be traced to the configuration that produced
-- it. Second, OpenCost's reserved vocabulary as first-class rows: an empty
-- repo_key is not "no cost", it is `__unallocated__`, and a bucket that is a
-- string in a dimension table can be joined, filtered and summed like any other.

-- One row per pull request, replaced on every re-attribution. Kept apart from
-- session_pr_link because that table is deleted and rebuilt per PR, while the
-- version stamp has to survive as the audit record of what ran.
CREATE TABLE IF NOT EXISTS tokenomics.attribution_run
(
    tenant_id           LowCardinality(String),
    repo_key            String,
    pr_number           UInt32,
    ruleset_version     UInt32,
    links_written       UInt32,
    ran_at              DateTime64(3),
    updated_at          DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, repo_key, pr_number);

-- The reserved vocabulary, as rows rather than as nulls. Modelling these as
-- rows makes "sum of parts == invoice" a testable invariant instead of an
-- aspiration.
CREATE TABLE IF NOT EXISTS tokenomics.dim_bucket
(
    bucket              String,
    label               String,
    -- False for `__filtered__`, which exists only so the kept subjects' numbers
    -- do not move when a filter is applied, and is dropped before display.
    reportable          Bool,
    description         String
)
ENGINE = ReplacingMergeTree
ORDER BY bucket;

INSERT INTO tokenomics.dim_bucket (bucket, label, reportable, description) VALUES
    ('__unallocated__', 'Unallocated', true,
     'Measured, but no attributing link was found.'),
    ('__shared__', 'Shared', true,
     'Deliberately spread across subjects by a share coefficient.'),
    ('__idle__', 'Idle', true,
     'Paid for and not consumed: seats, subscriptions, committed spend.'),
    ('__filtered__', 'Filtered out', false,
     'The share of a pool belonging to subjects a filter excluded. Computed over the unfiltered set so the kept subjects do not absorb it, then dropped.');

-- Every request carries a bucket. `repo_only` keeps its repo but has no PR, so
-- it is unallocated at the PR grain and directly allocated at the repo grain --
-- which is why the bucket is derived here rather than stored on the fact.
CREATE VIEW IF NOT EXISTS tokenomics.v_request_bucketed AS
SELECT
    *,
    if(attribution IN ('unattributed', 'repo_only'), '__unallocated__', '') AS bucket,
    attribution = 'commit_exact'                                AS is_exact,
    attribution = 'branch_inferred'                             AS is_inferred_strong,
    attribution = 'file_weak'                                   AS is_inferred_weak
FROM tokenomics.v_request_attributed;
