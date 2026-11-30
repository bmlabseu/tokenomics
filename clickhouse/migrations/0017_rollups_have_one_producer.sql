-- Every rollup is produced by the scheduled rebuild, and only by it.
--
-- agg_developer_daily, agg_team_daily and agg_tool_daily were the second hop of
-- a two-hop materialised-view chain:
--
--     metric_raw --[mv_metric_fact]--> fact_api_request --[mv_developer_daily]--> agg_developer_daily
--
-- The second hop did not fire. Rows written into fact_api_request by one
-- materialised view never reached the views defined on it, so these three
-- tables froze at whatever the last manual rebuild left behind while the facts
-- beneath them kept growing. Measured on a live stack before this migration:
-- 4,105 facts for the current day against 1,500 in the rollup, widening every
-- minute, on pages that read only rollups. No error anywhere. Every historical
-- day reconciled exactly, which is what made it invisible -- those days had been
-- repaired by hand.
--
-- The five task-rebuilt rollups were correct throughout. That correlation is the
-- diagnosis: MV-fed stale, task-fed current, no exceptions.
--
-- So the views are dropped rather than repaired. Keeping them would leave two
-- producers for one table, and an AggregatingMergeTree cannot tell a duplicate
-- from a larger number -- the rebuild deletes and re-inserts a day, and a view
-- that also fired for that day would silently double it. `analytics.tasks.rebuild`
-- now owns all eight.
--
-- The target tables and their data are untouched; only the producers change.

DROP VIEW IF EXISTS tokenomics.mv_developer_daily;
DROP VIEW IF EXISTS tokenomics.mv_team_daily;
DROP VIEW IF EXISTS tokenomics.mv_tool_daily;
