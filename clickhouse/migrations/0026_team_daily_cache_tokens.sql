-- Per-token-type sharing needs per-token-type token counts on the team rollup.
--
-- `attribution.sharing.allocate` has always taken a per-token-type cost
-- weight, but `agg_team_daily` only ever stored `input_tokens`/`output_tokens`
-- -- no cache_read or cache_creation -- so the only caller
-- (`analytics.queries._team_rows_with_sharing`) could never do better than one
-- blended `{"total": cost}` bucket per team. `fact_api_request` (this
-- rollup's source, via `analytics.tasks.rebuild`) has carried both columns
-- since 0001; this migration is the rollup catching up, not a new capture.
--
-- Not a real per-type *cost* split -- that would need per-model, per-day
-- pricing joined against a rollup that already merges both away, which is a
-- materially bigger change. `analytics.queries._cost_by_token_type` derives
-- an honest cost split from these counts instead, pro-rata within each
-- team's already-known total; see that function's docstring for exactly what
-- that approximates and where it is exact.

ALTER TABLE tokenomics.agg_team_daily
    ADD COLUMN IF NOT EXISTS cache_read_tokens AggregateFunction(sum, UInt64),
    ADD COLUMN IF NOT EXISTS cache_creation_tokens AggregateFunction(sum, UInt64);
