-- Tool results are not Claude Code only either.
--
-- 0019 widened mv_api_request and mv_tool_decision to match any agent's event
-- names, and said so in its own header, but mv_tool_result was not on that
-- list: it still filtered on the literal `claude_code.tool_result` name. Every
-- other agent's tool_result rows -- dsh, codex, cursor, opencode, copilot,
-- gemini_cli, reasonix, anything a customer wrote themselves -- were decoded,
-- written to event_raw, and dropped at exactly this fact boundary. The bug
-- 0019 fixed for cost and acceptance was still live for tool duration and
-- success rate: every dashboard reading `fact_tool_result` for a non-Claude
-- agent read zero, with nothing in any log to say why.
--
-- Same fix, same reasoning as 0019: match the suffix, not a list of known
-- agents, so an agent nobody has heard of still lands (as 'unknown' upstream,
-- via `enrich.tool_of`) instead of being silently discarded. The column list
-- is unchanged from 0001 -- `fact_tool_result` never grew a `tool` column the
-- way `fact_api_request` did, so this migration only widens the WHERE clause.
--
-- Materialised views do not backfill: this changes what lands from the next
-- insert onward, and history stays as it was recorded.

DROP VIEW IF EXISTS tokenomics.mv_tool_result;

CREATE MATERIALIZED VIEW tokenomics.mv_tool_result
TO tokenomics.fact_tool_result AS
SELECT
    tenant_id,
    ts,
    session_id,
    user_email,
    attributes['tool_name']                        AS tool_name,
    attributes['tool_use_id']                      AS tool_use_id,
    attributes['success'] = 'true'                 AS success,
    toUInt32OrZero(attributes['duration_ms'])      AS duration_ms,
    attributes['error_type']                       AS error_type,
    attributes['decision_source']                  AS decision_source,
    team_id
FROM tokenomics.event_raw
WHERE endsWith(event_name, '.tool_result');
