-- Immutable monthly close, and the append-only corrections that follow it.
--
-- After a period is closed a correction is never a mutation: it is an appended
-- reversal of the old amount plus a re-entry of the new one, which is FOCUS's
-- Ledger correction style. It is also the only style an append-only store can
-- honour -- Replacement needs an UPDATE and Delta loses the original.

-- The header. Postgres owns this record (it is what an admin signs off);
-- ClickHouse gets a copy so the analytics layer can tell a closed month from an
-- open one without a round trip to the control plane.
CREATE TABLE IF NOT EXISTS tokenomics.closed_period
(
    tenant_id           LowCardinality(String),
    period              Date,
    ruleset_version     UInt32,
    -- sha256 over the snapshotted rows in a fixed order. A later drift in
    -- closed_period_fact becomes detectable rather than arguable.
    fact_digest         String,
    row_count           UInt64,
    cost_usd_derived_micros UInt64,
    closed_at           DateTime64(3),
    updated_at          DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, period);

-- The snapshot itself, at the grain the close was signed off on. Plain
-- MergeTree: it is written once and never touched again.
CREATE TABLE IF NOT EXISTS tokenomics.closed_period_fact
(
    tenant_id           LowCardinality(String),
    period              Date,
    bucket              LowCardinality(String),
    repo_key            String,
    pr_number           UInt32,
    developer_id        String,
    team_id             LowCardinality(String),
    requests            UInt64,
    cost_usd_derived_micros UInt64,
    input_tokens        UInt64,
    output_tokens       UInt64,
    cache_read_tokens   UInt64,
    cache_creation_tokens UInt64,
    ruleset_version     UInt32,
    snapshot_at         DateTime64(3)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(period)
ORDER BY (tenant_id, period, bucket, repo_key, pr_number, developer_id);

-- One leg of a correction. Signed micros: a reversal is negative, so the ledger
-- is a plain sum and the arithmetic cannot drift.
CREATE TABLE IF NOT EXISTS tokenomics.restatement
(
    tenant_id           LowCardinality(String),
    period              Date,
    seq                 UInt32,
    -- The two legs of one correction share this, so a reversal and its re-entry
    -- can be shown as a pair.
    batch               String,
    kind                LowCardinality(String),
    bucket              LowCardinality(String),
    repo_key            String,
    pr_number           UInt32,
    developer_id        String,
    team_id             LowCardinality(String),
    amount_micros       Int64,
    reason              String,
    ruleset_version     UInt32,
    created_at          DateTime64(3)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(period)
ORDER BY (tenant_id, period, seq);

-- What a closed period is worth now: what was signed off, plus every appended
-- correction. Both halves stay visible, which is the point of the Ledger style.
CREATE VIEW IF NOT EXISTS tokenomics.v_period_ledger AS
SELECT
    tenant_id,
    period,
    bucket,
    repo_key,
    pr_number,
    developer_id,
    team_id,
    sum(snapshot_micros)                        AS snapshot_total_micros,
    sum(restated_micros)                        AS restated_total_micros,
    sum(snapshot_micros) + sum(restated_micros) AS cost_usd_derived_micros
FROM
(
    SELECT
        tenant_id, period, bucket, repo_key, pr_number, developer_id, team_id,
        toInt64(cost_usd_derived_micros)        AS snapshot_micros,
        toInt64(0)                              AS restated_micros
    FROM tokenomics.closed_period_fact
    UNION ALL
    SELECT
        tenant_id, period, bucket, repo_key, pr_number, developer_id, team_id,
        toInt64(0)                              AS snapshot_micros,
        amount_micros                           AS restated_micros
    FROM tokenomics.restatement
)
GROUP BY tenant_id, period, bucket, repo_key, pr_number, developer_id, team_id;
