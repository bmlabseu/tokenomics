-- Vendor OAuth quota snapshots, pushed by the developer-machine probe
-- (agent/readers/quota_probe.py) rather than measured from OTLP traffic:
-- the five_hour/weekly/monthly caps live only on each vendor's own
-- undocumented usage endpoint, not on anything Claude Code/Codex/Copilot/
-- Gemini CLI/Kimi CLI export themselves.
--
-- No developer_id column, deliberately. The probe authenticates with the
-- same fleet-wide ingest key `agent/hooks/cc_context.py` already uses, and
-- CLAUDE.md invariant 1 draws the identity line there: "never an email
-- beyond what the ingest key already implies". A quota window is one
-- developer's personal OAuth allowance (a Claude Pro seat's 5-hour window
-- belongs to the account that logged in, not the org), so with several
-- developers running the probe under one shared key, the read side's
-- `argMax(..., ingested_at)` per (provider, window_kind) returns whichever
-- laptop synced most recently -- a deliberately coarse "how close is
-- *someone* on this team to the cap" signal, not a per-seat breakdown.
-- Giving this table a real per-developer dimension is a follow-up that needs
-- a stronger identity than a shared bearer key can honestly provide, not
-- something to fake here with a self-reported id the probe could get wrong.
--
-- `used`/`limit_value` are native to the provider: percentage points
-- (0-100, limit_value = 100) for every rate-limited window, raw
-- balance/allowance units for `credits`. Never a fraction pre-divided by the
-- probe, so the read side (backend/quota/pace.py) keeps one formula across
-- every provider rather than reverse-engineering which vendor already
-- normalised its own number.
--
-- ReplacingMergeTree(ingested_at): re-running the probe against a window
-- that has not moved since the last sync is a no-op the next merge
-- collapses -- same dedup rationale as fact_api_request's 0025.

CREATE TABLE IF NOT EXISTS tokenomics.quota_snapshot
(
    tenant_id     LowCardinality(String),
    -- claude | codex | copilot | gemini | kimi
    provider      LowCardinality(String),
    -- five_hour | weekly | monthly | credits
    window_kind   LowCardinality(String),
    used          Float64,
    -- Nullable, not zero: a window with no fixed ceiling (an uncapped
    -- credits balance) has no limit to report, and 0 would read as "already
    -- exhausted" instead of "no claim".
    limit_value   Nullable(Float64),
    resets_at     Nullable(DateTime64(3)),
    captured_at   DateTime64(3),
    -- Always 'live' today (the vendor's own usage endpoint, read straight
    -- off the developer's machine). The column exists so a later
    -- derived/estimated source is a new value, not a schema change.
    source        LowCardinality(String),
    ingested_at   DateTime64(3) DEFAULT now()
)
ENGINE = ReplacingMergeTree(ingested_at)
ORDER BY (tenant_id, provider, window_kind, captured_at)
TTL toDateTime(captured_at) + INTERVAL 400 DAY;
