-- Acceptance comes from tool_decision, not tool_result: a tool_result row only
-- exists if the tool ran, so a rejection leaves no trace there and acceptance
-- derived from it is structurally 100%.

CREATE TABLE IF NOT EXISTS tokenomics.fact_tool_decision
(
    tenant_id           LowCardinality(String),
    ts                  DateTime64(3),
    session_id          String,
    user_email          String,
    developer_id        String,
    tool                LowCardinality(String),
    tool_name           LowCardinality(String),
    -- accept | reject, as emitted by the CLI.
    decision            LowCardinality(String),
    -- Which rung decided: config allowlist, user prompt, permission mode.
    source              LowCardinality(String),
    team_id             LowCardinality(String)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (tenant_id, toDate(ts), tool_name, ts)
TTL toDateTime(ts) + INTERVAL 400 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS tokenomics.mv_tool_decision
TO tokenomics.fact_tool_decision AS
SELECT
    tenant_id,
    ts,
    session_id,
    user_email,
    developer_id,
    tool,
    attributes['tool_name']                        AS tool_name,
    attributes['decision']                         AS decision,
    attributes['source']                           AS source,
    team_id
FROM tokenomics.event_raw
WHERE event_name = 'claude_code.tool_decision';
