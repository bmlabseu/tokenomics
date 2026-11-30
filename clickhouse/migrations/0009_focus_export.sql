-- FOCUS 1.4 CostAndUsage, as a view over the attributed fact.
--
-- FOCUS is the FinOps Foundation's open billing-data schema (CC-BY-4.0).
-- CloudZero, Vantage and Finout all ingest it and none of them has a concept of
-- a pull request, so emitting a conformant dataset with our `x_` extras turns
-- them into distribution rather than competition.
--
-- Deviations from the indicative mapping, and why:
--   * ProviderName / PublisherName were removed in 1.4 (deprecated in 1.3).
--     Their successors are ServiceProviderName and HostProviderName.
--   * One row per (day, session, model), not per token class. Splitting a
--     request's cost across input/output/cache would need the price table,
--     which lives in Postgres; a per-class row whose costs did not sum back to
--     the request would break FOCUS's summable-metric contract. The class
--     breakdown is carried in x_ columns instead.
--   * BilledCost is our derived figure, not an invoice line. x_TokenomicsCostIsCalculated
--     says so on every row -- FOCUS 1.4 has no general calculated-vs-observed
--     column (AllocatedMethodId covers split cost allocation only, and we emit
--     no origin charges for it to reconcile against).

DROP VIEW IF EXISTS tokenomics.v_focus_cost_and_usage;

CREATE VIEW tokenomics.v_focus_cost_and_usage AS
SELECT
    tenant_id,
    charge_day,

    -- Mandatory, in BillingCurrency. All four costs are the same number: we
    -- derive one price per model per day and model neither commitments nor a
    -- separate negotiated rate in the fact store.
    toDecimal64(cost_derived_micros, 6) / 1000000              AS BilledCost,
    toDecimal64(cost_derived_micros, 6) / 1000000              AS ContractedCost,
    toDecimal64(cost_derived_micros, 6) / 1000000              AS EffectiveCost,
    toDecimal64(cost_derived_micros, 6) / 1000000              AS ListCost,

    tenant_id                                                  AS BillingAccountId,
    tenant_id                                                  AS BillingAccountName,
    'Organization'                                             AS BillingAccountType,
    -- MUST be a national currency; tokens are a pricing unit here, not a
    -- virtual currency, because Anthropic prices per token in USD rather than
    -- selling a prepaid token allocation.
    'USD'                                                      AS BillingCurrency,

    toDateTime(toStartOfMonth(charge_day))                     AS BillingPeriodStart,
    toDateTime(toStartOfMonth(charge_day) + INTERVAL 1 MONTH)  AS BillingPeriodEnd,
    -- Exclusive end bound, per the spec.
    toDateTime(charge_day)                                     AS ChargePeriodStart,
    toDateTime(charge_day + INTERVAL 1 DAY)                    AS ChargePeriodEnd,

    'Usage'                                                    AS ChargeCategory,
    -- Only 'Correction' is allowed; anything else MUST be null.
    CAST(NULL AS Nullable(String))                             AS ChargeClass,
    concat(service_name, ' usage: ', model)                    AS ChargeDescription,
    'Usage-Based'                                              AS ChargeFrequency,

    toDecimal64(tokens_total, 0)                               AS ConsumedQuantity,
    'Tokens'                                                   AS ConsumedUnit,
    toDecimal64(tokens_total, 0)                               AS PricingQuantity,
    'Tokens'                                                   AS PricingUnit,
    'Standard'                                                 AS PricingCategory,

    if(tokens_total = 0, NULL,
       divideDecimal(toDecimal128(cost_derived_micros, 0),
                     toDecimal128(tokens_total, 0) * 1000000, 12))
                                                               AS ListUnitPrice,
    if(tokens_total = 0, NULL,
       divideDecimal(toDecimal128(cost_derived_micros, 0),
                     toDecimal128(tokens_total, 0) * 1000000, 12))
                                                               AS ContractedUnitPrice,

    -- Pricing currency equals billing currency, so the 1.2 columns mirror the
    -- national-currency ones. The API can re-project them into tokens-as-virtual
    -- currency, which is the other reading 1.2 supports.
    'USD'                                                      AS PricingCurrency,
    EffectiveCost                                              AS PricingCurrencyEffectiveCost,
    ListUnitPrice                                              AS PricingCurrencyListUnitPrice,
    ContractedUnitPrice                                        AS PricingCurrencyContractedUnitPrice,

    'Anthropic'                                                AS ServiceProviderName,
    'Anthropic'                                                AS HostProviderName,
    'Anthropic'                                                AS InvoiceIssuerName,
    service_name                                               AS ServiceName,
    'AI and Machine Learning'                                  AS ServiceCategory,
    'Generative AI'                                            AS ServiceSubcategory,

    concat('anthropic/', model)                                AS SkuId,
    concat('anthropic/', model, '/tokens')                     AS SkuPriceId,
    'Tokens'                                                   AS SkuMeter,

    -- The session is the smallest thing that has an identity and a cost.
    nullIf(session_id, '')                                     AS ResourceId,
    nullIf(session_id, '')                                     AS ResourceName,
    if(session_id = '', NULL, 'Coding agent session')          AS ResourceType,

    nullIf(team_id, '')                                        AS SubAccountId,
    nullIf(team_id, '')                                        AS SubAccountName,
    if(team_id = '', NULL, 'Team')                             AS SubAccountType,

    -- Key-Value Format: a flat JSON object, values scalar only.
    toJSONString(map(
        'repository', repo_key,
        'branch',     branch,
        'developer',  if(developer_id != '', developer_id, user_email)
    ))                                                         AS Tags,

    -- ---- x_ custom columns: our differentiators -------------------------
    toDecimal64(confidence, 4)                                 AS x_TokenomicsAttributionConfidence,
    nullIf(method, '')                                         AS x_TokenomicsAttributionMethod,
    nullIf(branch, '')                                         AS x_TokenomicsBranch,
    tok_cache_creation                                         AS x_TokenomicsCacheCreationTokens,
    tok_cache_read                                             AS x_TokenomicsCacheReadTokens,
    nullIf(head_sha, '')                                       AS x_TokenomicsCommitSha,
    -- Every cost here is computed from our dated price table, never read off an
    -- invoice. Saying so on the row is the point.
    true                                                       AS x_TokenomicsCostIsCalculated,
    'tokenomics_dated_price_table'                                   AS x_TokenomicsCostMethod,
    tok_input                                                  AS x_TokenomicsInputTokens,
    tok_output                                                 AS x_TokenomicsOutputTokens,
    if(pr_number = 0, NULL, pr_number)                         AS x_TokenomicsPullRequest,
    tok_reasoning                                              AS x_TokenomicsReasoningTokens,
    nullIf(repo_key, '')                                       AS x_TokenomicsRepository,
    requests                                                   AS x_TokenomicsRequestCount,
    -- Person vs agent subject (docs/subject-model.md). Every row the OTel path
    -- produces today is person-subject; agent spend arrives by another route.
    'person'                                                   AS x_TokenomicsSubjectType,
    tool                                                       AS x_TokenomicsTool,
    -- Reconciliation input only. Claude Code's cost_usd is a client-side
    -- estimate, which is why it is an x_ column and not BilledCost.
    toDecimal64(cost_vendor_micros, 6) / 1000000               AS x_TokenomicsVendorReportedCost
FROM
(
    SELECT
        a.tenant_id                                    AS tenant_id,
        toDate(a.ts)                                   AS charge_day,
        a.session_id                                   AS session_id,
        a.model                                        AS model,
        a.developer_id                                 AS developer_id,
        a.user_email                                   AS user_email,
        a.team_id                                      AS team_id,
        a.repo_key                                     AS repo_key,
        a.branch                                       AS branch,
        a.pr_number                                    AS pr_number,
        a.method                                       AS method,
        max(a.confidence)                              AS confidence,
        any(f.tool)                                    AS tool,
        if(any(f.tool) = 'claude_code', 'Claude Code', any(f.tool))  AS service_name,
        any(si.head_sha)                               AS head_sha,
        count()                                        AS requests,
        sum(a.cost_usd_derived_micros)                 AS cost_derived_micros,
        sum(a.cost_usd_vendor_micros)                  AS cost_vendor_micros,
        -- Named apart from the source columns: an alias that shadows one it
        -- also aggregates resolves as a nested aggregate and is rejected.
        sum(a.input_tokens)                            AS tok_input,
        sum(a.output_tokens)                           AS tok_output,
        sum(a.cache_read_tokens)                       AS tok_cache_read,
        sum(a.cache_creation_tokens)                   AS tok_cache_creation,
        sum(f.tokens_reasoning)                        AS tok_reasoning,
        sum(a.input_tokens + a.output_tokens + a.cache_read_tokens
            + a.cache_creation_tokens + f.tokens_reasoning) AS tokens_total
    FROM tokenomics.v_request_attributed AS a
    -- `tool` and `tokens_reasoning` are on the fact but not on the attributed
    -- view, and that view is another migration's file. Joining back on the row
    -- identity is the version that cannot drift.
    LEFT JOIN
    (
        SELECT tenant_id, request_uid, tool, tokens_reasoning
        FROM tokenomics.fact_api_request
    ) AS f
        ON a.tenant_id = f.tenant_id AND a.request_uid = f.request_uid
    LEFT JOIN
    (
        SELECT tenant_id, session_id, repo_key, branch,
               argMax(head_sha, valid_from) AS head_sha
        FROM tokenomics.session_interval FINAL
        GROUP BY tenant_id, session_id, repo_key, branch
    ) AS si
        ON a.tenant_id = si.tenant_id
       AND a.session_id = si.session_id
       AND a.repo_key = si.repo_key
       AND a.branch = si.branch
    GROUP BY
        tenant_id, charge_day, session_id, model, developer_id, user_email,
        team_id, repo_key, branch, pr_number, method
);
