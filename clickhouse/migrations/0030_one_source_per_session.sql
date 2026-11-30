-- One request, one charge: count a session from one ingest path, not both.
--
-- Claude Code now exports every request twice: as a `claude_code.api_request`
-- log event (context_source '') and as `token.usage`/`cost.usage` metric deltas
-- (context_source 'metric'). Migration 0013 made the metric path a first-class
-- source for versions that sent no events, and warned that a version emitting
-- BOTH would count tokens twice. That version shipped, and every figure summed
-- straight off fact_api_request roughly doubled while each path on its own
-- still reconciled.
--
-- v_fact_billable is the one place the rule lives: a session with any event
-- row is counted from its events (one row per request, with request ids and
-- durations); a session that never sent an event is counted from its metrics.
-- It is parameterised on the tenant so the "does this session have events"
-- set is built per tenant rather than across every customer, and so a session
-- id one tenant happens to share with another can never suppress the other's
-- rows. Every cost-bearing read goes through it, including the two views below.

-- Both views below read v_request_attributed, so they go first.
DROP VIEW IF EXISTS tokenomics.v_focus_cost_and_usage;

DROP VIEW IF EXISTS tokenomics.v_request_bucketed;

DROP VIEW IF EXISTS tokenomics.v_request_attributed;

DROP VIEW IF EXISTS tokenomics.v_fact_billable;

-- Identity is taken per session as well. The event path carries only an
-- anonymous user.id; the email, account and resolved developer arrive on the
-- metric rows of the same session. Dropping those rows without carrying their
-- identity over would move every such request onto an unknown developer.
CREATE VIEW tokenomics.v_fact_billable AS
SELECT f.* REPLACE (
    if(f.user_email != '', f.user_email, s.user_email)                      AS user_email,
    if(f.user_account_uuid != '', f.user_account_uuid, s.user_account_uuid) AS user_account_uuid,
    if(f.organization_id != '', f.organization_id, s.organization_id)       AS organization_id,
    if(f.developer_id != '', f.developer_id, s.developer_id)                AS developer_id,
    if(f.team_id != '', f.team_id, s.team_id)                               AS team_id
)
FROM tokenomics.fact_api_request AS f FINAL
LEFT JOIN
(
    SELECT
        session_id,
        anyIf(user_email, user_email != '')               AS user_email,
        anyIf(user_account_uuid, user_account_uuid != '') AS user_account_uuid,
        anyIf(organization_id, organization_id != '')     AS organization_id,
        anyIf(developer_id, developer_id != '')           AS developer_id,
        anyIf(team_id, team_id != '')                     AS team_id
    FROM tokenomics.fact_api_request
    WHERE tenant_id = {tenant_id:String} AND session_id != ''
    GROUP BY session_id
) AS s ON f.session_id = s.session_id
WHERE f.tenant_id = {tenant_id:String}
  AND NOT (
      f.context_source = 'metric'
      AND f.session_id IN (
          SELECT session_id
          FROM tokenomics.fact_api_request
          WHERE tenant_id = {tenant_id:String}
            AND context_source != 'metric'
            AND session_id != ''
      )
  );


CREATE VIEW tokenomics.v_request_attributed AS SELECT request_uid, tenant_id, ts, session_id, developer_id, user_email, team_id, model, billing_mode, cost_usd_derived_micros, cost_usd_vendor_micros, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, branch, argMax(pr_number, link_confidence) AS pr_number, argMax(link_method, link_confidence) AS method, greatest(max(link_confidence), 0) AS confidence, if(session_repo_key = '', argMax(link_repo_key, link_confidence), session_repo_key) AS repo_key, multiIf(method = 'commit_sha', 'commit_exact', method = 'branch', 'branch_inferred', method = 'file_overlap', 'file_weak', repo_key != '', 'repo_only', 'unattributed') AS attribution FROM (SELECT f.request_uid AS request_uid, f.tenant_id AS tenant_id, f.ts AS ts, f.session_id AS session_id, f.developer_id AS developer_id, f.user_email AS user_email, f.team_id AS team_id, f.model AS model, f.billing_mode AS billing_mode, f.cost_usd_derived_micros AS cost_usd_derived_micros, f.cost_usd_vendor_micros AS cost_usd_vendor_micros, f.input_tokens AS input_tokens, f.output_tokens AS output_tokens, f.cache_read_tokens AS cache_read_tokens, f.cache_creation_tokens AS cache_creation_tokens, si.repo_key AS session_repo_key, si.branch AS branch, (f.ts >= pl.window_start) AND (f.ts <= pl.window_end) AS in_window, if(in_window, pl.pr_number, 0) AS pr_number, if(in_window, pl.repo_key, '') AS link_repo_key, if(in_window, pl.method, '') AS link_method, if(in_window, pl.confidence, -1) AS link_confidence FROM tokenomics.v_fact_billable(tenant_id = {tenant_id:String}) AS f ASOF LEFT JOIN (SELECT tenant_id, session_id, repo_key, branch, valid_from FROM tokenomics.session_interval FINAL WHERE tenant_id = {tenant_id:String}) AS si ON (f.tenant_id = si.tenant_id) AND (f.session_id = si.session_id) AND (f.ts >= si.valid_from) LEFT JOIN (SELECT tenant_id, session_id, pr_number, repo_key, method, confidence, window_start, window_end FROM tokenomics.session_pr_link FINAL WHERE tenant_id = {tenant_id:String} AND deleted = 0) AS pl ON (f.tenant_id = pl.tenant_id) AND (f.session_id = pl.session_id)) GROUP BY request_uid, tenant_id, ts, session_id, developer_id, user_email, team_id, model, billing_mode, cost_usd_derived_micros, cost_usd_vendor_micros, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, session_repo_key, branch;

CREATE VIEW tokenomics.v_request_bucketed AS
SELECT
    *,
    if(attribution IN ('unattributed', 'repo_only'), '__unallocated__', '') AS bucket,
    attribution = 'commit_exact'                                AS is_exact,
    attribution = 'branch_inferred'                             AS is_inferred_strong,
    attribution = 'file_weak'                                   AS is_inferred_weak
FROM tokenomics.v_request_attributed(tenant_id = {tenant_id:String});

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
    FROM tokenomics.v_request_attributed(tenant_id = {tenant_id:String}) AS a
    -- `tool` and `tokens_reasoning` are on the fact but not on the attributed
    -- view, and that view is another migration's file. Joining back on the row
    -- identity is the version that cannot drift.
    LEFT JOIN
    (
        SELECT tenant_id, request_uid, tool, tokens_reasoning
        FROM tokenomics.fact_api_request
        WHERE tenant_id = {tenant_id:String}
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
