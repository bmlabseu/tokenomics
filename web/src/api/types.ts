/* Wire shapes, hand-written from the Django views.
 *
 * `manage.py spectacular` currently emits 56 errors -- the analytics and
 * onboarding views are plain APIViews with no serializer, so drf-spectacular
 * cannot infer a response body for any of them. Until those views carry
 * `@extend_schema`, generating this file would produce `additionalProperties`
 * and nothing else. Sources:
 *   backend/analytics/{views,queries}.py
 *   backend/onboarding/{views,verify}.py, backend/onboarding/agents/base.py
 *   backend/focus/{views,columns}.py
 *   backend/accounts/auth_registry.py */

// -- the metric envelope ------------------------------------------------------

/** Which rung of the attribution ladder placed the spend. Ordered strongest
 *  first; `AttributionChip` maps this to a filled-bar count. */
export type AttributionRung = 'exact' | 'inferred_strong' | 'inferred_weak' | 'unattributed'

export type MetricUnit = 'usd_micros' | 'tokens' | 'ms' | 'count' | (string & {})

/** Invariant 6: every number in a response arrives wrapped. `estimated` and
 *  `attribution` are orthogonal and travel independently. */
export interface Metric {
  /** Null exactly when `suppressed` -- the backend nulls it in `Metric.as_dict`. */
  value: number | null
  unit: MetricUnit
  attribution: Partial<Record<AttributionRung, number>>
  estimated: boolean
  suppressed: boolean
}

// -- analytics ----------------------------------------------------------------

export interface Coverage {
  exact: number
  inferred_strong: number
  inferred_weak: number
  unattributed: number
  total: number
  /** Null when total is 0: no spend has no coverage, which is not 0% coverage. */
  attributed_pct: number | null
}

export interface TeamRow {
  team_id: string
  developers: number
  sessions: number
  requests: number
  cost: Metric
  direct_cost: Metric
  shared_cost: Metric
  shared_method: string | null
  input_tokens: Metric
  output_tokens: Metric
}

/** The agent-subject row (docs/subject-model.md): a production agent, not a
 *  person. No `developers`/`sessions` field -- a deployed service has
 *  neither -- and no suppression state anywhere in the response: agent
 *  spend carries no personal data, so the person-side privacy floor does
 *  not apply here. */
export interface AgentRow {
  agent_service: string
  agent_environment: string
  owning_team: string
  model: string
  requests: number
  cost: Metric
  vendor_cost: Metric
  input_tokens: Metric
  output_tokens: Metric
  customers: number
}

export interface AgentListResponse {
  results: AgentRow[]
}

export interface DeveloperRow {
  developer_id: string
  user_email: string | null
  /* Empty unless the organisation supplied one; the UI falls back to initials. */
  avatar_url: string
  team_id: string | null
  sessions: number
  requests: number
  cost: Metric
  input_tokens: Metric
  output_tokens: Metric
  cache_read_tokens: Metric
}

/** Why we believe an agent was involved. A list, because the signals are
 *  independent and more are coming as outside agents gain PR links. */
export interface AiUse {
  used: boolean
  signals: string[]
  labels: string[]
}

export interface PullRequestRow {
  pr_number: number
  repo_key: string
  title: string
  branch: string | null
  state: 'open' | 'merged' | 'closed'
  opened_at: string
  merged_at: string | null
  additions: number
  deletions: number
  changed_files: number
  ai: AiUse
  sessions: number
  developers: number
  last_activity: string | null
  /** value is null when nothing was measured, which is not the same as
   *  suppressed. A PR with no cost row did not cost nothing. */
  cost: Metric
  input_tokens: Metric
  output_tokens: Metric
}

export interface ToolAcceptanceRow {
  tool_name: string
  accepted: number
  rejected: number
  accept_rate: number | null
}

/** Tokens processed in the window. Cache reads are broken out because they
 *  dominate -- 98% of a real week -- so a bare total looks implausible. */
export interface TokenTotals {
  total: Metric
  input: Metric
  output: Metric
  cache_read: Metric
}

/** What the organisation actually paid.
 *
 *  `total` is metered money plus prorated seat cost. The per-token figure for
 *  seat-covered work is NOT added — the seat already paid for those tokens —
 *  it becomes `at_api_rates`, and the difference is the saving. */
export interface SpendSummary {
  total_micros: number
  metered_micros: number
  subscription_micros: number
  seats: number
  /** Positive is a saving. Negative means the seats cost more than the work
   *  would have on the API, which is worth seeing rather than hiding. */
  saved_micros: number
  at_api_rates_micros: number
  complete: boolean
  unpriced_plans: string[]
}

export interface OverviewResponse {
  coverage: Coverage
  spend: SpendSummary
  tokens: TokenTotals
  teams: TeamRow[]
}

export type DeveloperGranularity = 'individual' | 'team_only'

export interface DeveloperListResponse {
  granularity: DeveloperGranularity
  results: DeveloperRow[]
  suppressed: boolean
  /** Present only when suppressed, e.g. 'individual_reporting_disabled'. */
  reason?: string
  detail?: string
}

export interface TeamListResponse {
  results: TeamRow[]
  min_group_size: number
}

export interface PullRequestListResponse {
  results: PullRequestRow[]
  coverage: Coverage
  total: number
  offset: number
  limit: number
}

export interface ToolAcceptanceResponse {
  results: ToolAcceptanceRow[]
}

/** Query string accepted by every analytics endpoint (`analytics.views.WindowParams`). */
export interface WindowParams {
  start?: string
  end?: string
  tz?: string
  granularity?: 'hour' | 'day' | 'week' | 'month'
}

// -- onboarding ---------------------------------------------------------------

export interface Snippet {
  id: string
  label: string
  language: string
  content: string
}

export interface SetupStep {
  id: string
  title: string
  detail: string
  snippet_id: string
}

export interface Install {
  label: string
  docs_url: string
  command: string
}

export interface VerifyTarget {
  command: string
  endpoint: string
}

export interface Alternative {
  kind: string
  label: string
  detail: string
  docs_url?: string
}

/** Purely declarative. The SPA renders one tab per descriptor and knows the
 *  name of no CLI -- adding an agent is a backend module, never a frontend change. */
export interface AgentDescriptor {
  key: string
  label: string
  supported: boolean
  install: Install
  steps: SetupStep[]
  snippets: Snippet[]
  verify: VerifyTarget
  notes: string[]
  /** Why there is no local setup. Shown instead of hiding an unsupported agent. */
  reason: string
  alternative: Alternative | null
}

export interface IngestKey {
  value: string
  available: boolean
  label: string
}

export interface SetupResponse {
  tenant: { slug: string; name: string }
  endpoint: string
  ingest_key: IngestKey
  agents: AgentDescriptor[]
}

export type VerifyStatus = 'waiting' | 'partial' | 'ok'

export interface VerifyCheck {
  id: string
  label: string
  ok: boolean
  last_seen: string | null
  /** Diagnosis, not a boolean: every failure mode here is silent by design. */
  hint: string
}

export interface VerifyResponse {
  status: VerifyStatus
  window_hours: number
  poll_after_seconds: number
  checks: VerifyCheck[]
}

// -- identity / session -------------------------------------------------------

export type Role = 'owner' | 'admin' | 'team_lead' | 'member' | 'billing'

export interface TenantRef {
  slug: string
  name: string
}

export interface Membership {
  tenant: TenantRef
  role: Role
  team: { external_id: string; name: string } | null
  source: string
}

export interface MeResponse {
  user: { id: number; email: string; display_name: string }
  memberships: Membership[]
  active_tenant: TenantRef | null
  role: Role | null
  features: Record<string, boolean>
  /** Flag names at least one installed plugin declares via `provides_features`,
   *  regardless of tenant entitlement -- see `FeatureGate.vue`'s own comment
   *  on why this is a separate axis from `features`. */
  plugin_features: string[]
}

// -- seats (the ledger of who earns their seat and who does not) --------------

/** One subscription seat, most-idle-first. `backend/analytics/views.py:SeatListView`
 *  and `backend/analytics/spend.py:Seat`. */
export type SeatVerdict = 'idle' | 'earning' | 'unpriced'

export interface SeatRow {
  developer_id: string
  display_name: string
  plans: string[]
  months: number
  /** What the seat actually cost over the window. */
  seat_micros: number
  /** What the same seat-covered work would have cost at API rates, for
   *  comparison only -- never money, never added to a total. */
  at_api_rates_micros: number
  /** Seat money the work did not consume, floored at zero. */
  idle_micros: number
  verdict: SeatVerdict
}

export interface SeatListResponse {
  /** Seat money nobody consumed, over every seat including withheld ones,
   *  summed per seat rather than netted across them. */
  idle_micros: number
  /** Seats counted in the total above but absent from `results`, because the
   *  developer objected to individual reporting. */
  withheld_seats: number
  unpriced_plans: string[]
  seat_count: number
  granularity: 'individual' | 'team_only'
  suppressed: boolean
  reason?: string
  detail?: string
  results: SeatRow[]
}

// -- connectors (vendor sync + reconciliation) --------------------------------
//
// `backend/connectors/` has the registry (providers/), the per-tenant
// `ConnectorConnection` model + sync tasks (models.py, generic.py, tasks.py),
// `reconcile.py:reconciliation_by_provider`, and now a view/serializer layer
// (`backend/connectors/views.py`) exposing all three below. Covers the generic
// registry only -- `AnthropicConnection` and `LiteLLMConnection` are separate,
// one-to-one models with their own paths and are not part of this surface.

/** `backend/connectors/base.py` registry keys, as `available()` reports them. */
export interface ConnectorDescriptor {
  key: string
  display_name: string
  /** `base.ManagedAgentProvider` vs `base.UsageProvider` -- a deployed-agent
   *  platform reports agent spend, not a person's. */
  kind: 'managed_agent' | 'usage'
  /** `base.Capability` values the provider declares, so the UI never promises a
   *  dimension the vendor does not publish. */
  capabilities: string[]
}

/** A tenant's stored credential for one provider. Shapes are non-secret: the
 *  credential itself stays in the backend's encryption envelope. */
export interface ConnectorConnection {
  provider: string
  /** Non-secret constructor input the provider still needs: region, project,
   *  workspace, location. */
  config: Record<string, string>
  enabled: boolean
  synced_at: string | null
  last_error: string
  last_error_at: string | null
}

/** GET/POST /settings/connectors. */
export interface ConnectorListResponse {
  available: ConnectorDescriptor[]
  connections: ConnectorConnection[]
}

/** POST /settings/connectors body. `creds` never survives past this request --
 *  it is write-only on the backend and is never echoed back in a response. */
export interface ConnectorCreateRequest {
  provider: string
  creds: Record<string, string>
  config?: Record<string, string>
}

/** POST /connectors/{provider}/probe. */
export interface ConnectorProbeResponse {
  ok: boolean
  hint: string
  detail: Record<string, string>
}

/** `backend/connectors/reconcile.py:reconciliation_by_provider` -- vendor vs
 *  derived drift, grouped by provider. Both figures are integer micros. */
export interface ProviderReconciliation {
  provider: string
  /** What the publisher claims. A reconciliation input, never a displayed cost. */
  vendor_micros: number | null
  /** The product's number, from our own dated price table. */
  derived_micros: number | null
  /** derived minus vendor; null when either side is missing. */
  delta_micros: number | null
  rows: number
  /** True when any row is still inside FINALITY_DAYS: enterprise figures are
   *  revised after the fact. */
  provisional: boolean
}

/** GET /settings/connectors/reconciliation. */
export interface ReconciliationResponse {
  providers: ProviderReconciliation[]
}

// -- settings -----------------------------------------------------------------

/** `backend/tenants/views.py:DataPolicySerializer`.
 *
 * Readable by any member: this is configuration about the organisation, not
 * personal data about one, and someone whose own numbers are suppressed
 * deserves to see why without asking an admin. */
export interface DataPolicy {
  reporting_granularity: 'individual' | 'team_only'
  min_group_size: number
  raw_event_retention_days: number
  rollup_retention_days: number
  collect_file_paths: boolean
  hash_file_paths: boolean
  collect_tool_details: boolean
  collect_prompts: boolean
  collect_line_attribution: boolean

  /** Repositories with no remote — `rootcommit:` keys. */
  collect_local_repos: boolean
  /** Remotes belonging to nobody this organisation has connected. */
  collect_unknown_repos: boolean
  /** Globs counted as the organisation's own: `github.com/acme/*`. */
  repo_allow: string[]

  lawful_basis_note: string
  works_council_approved_at: string | null

  /** Read-only. False until at least one owner or pattern is known, and while
   *  it is false `collect_unknown_repos` decides nothing — see vcs/scoping.py.
   *  Surfaced so an admin who switches it on and sees no change is told why. */
  repo_filter_enforcing: boolean
  /** Read-only. Owners, never repository names. */
  repo_owners: string[]
}

export type DataPolicyPatch = Partial<Omit<DataPolicy, 'repo_filter_enforcing' | 'repo_owners'>>

// -- monthly close --------------------------------------------------------------

/** `backend/attribution/close.py:CloseCheck`. Plain numbers rather than
 *  `Metric` envelopes: this is a guard's diagnostic about a period that has
 *  not been signed off, not a figure anyone reports. */
export interface CloseCheck {
  open_intervals: number
  late_sessions: number
  already_closed: boolean
  ledger_preview_micros: number
}

/** One row of `GET periods`: a month that has already been signed off. */
export interface PeriodRow {
  /** YYYY-MM. */
  period: string
  closed_at: string
  closed_by: string | null
  ruleset_version: number
  row_count: number
  /** What was signed off. */
  cost_usd_derived_micros: Metric
  /** The signed total plus every restatement since -- the period as it stands now. */
  ledger_total_micros: Metric
  restatements: number
}

export interface PeriodListResponse {
  periods: PeriodRow[]
  next_closable: {
    /** YYYY-MM. */
    period: string
    check: CloseCheck
  }
}

export interface PeriodCloseRequest {
  dry_run?: boolean
  force?: boolean
}

/** `POST periods/{period}/close` returns a `CloseCheck` on a dry run, and a
 *  `PeriodRow` once it actually closes. */
export type PeriodCloseResponse = CloseCheck | PeriodRow

/** `backend/attribution/models.py:AttributionRule`, as seen through
 *  `GET attribution/rules`. */
export interface AttributionRuleRow {
  position: number
  method: string
  grade: 'exact' | 'inferred_strong' | 'inferred_weak'
  confidence: number
}

export interface AttributionRuleSetResponse {
  version: number
  effective_from: string
  note: string
  rules: AttributionRuleRow[]
}

// -- members, invitations, read API keys --------------------------------------

/** `backend/tenants/views.py:TeamOptionSerializer` -- read-only, for the
 *  team_lead assignment picker. Teams themselves come from telemetry
 *  ingestion, not from this API. */
export interface TeamOption {
  id: number
  name: string
}

export interface TeamOptionListResponse {
  teams: TeamOption[]
}

/** `backend/tenants/views.py:MemberSerializer`. */
export interface Member {
  id: number
  user: { id: number; email: string; display_name: string }
  role: Role
  team: { id: number; name: string } | null
  source: string
  created_at: string
}

export interface MemberListResponse {
  members: Member[]
}

/** PATCH body for one membership. `team` is required, and validated
 *  server-side, only when `role` is `team_lead`. */
export interface MemberUpdate {
  role: Role
  team?: number | null
}

/** `backend/tenants/views.py:PendingInvitationSerializer` -- never the token. */
export interface PendingInvitation {
  id: number
  email: string
  role: Role
  invited_by: string | null
  created_at: string
  expires_at: string
}

export interface InvitationListResponse {
  invitations: PendingInvitation[]
}

export interface InviteMemberRequest {
  email: string
  role: Role
}

/** `backend/tenants/views.py:InvitationResponseSerializer`. */
export interface InvitationResponse {
  email: string
  role: Role
  tenant: string
  expires_at: string
}

/** `backend/tenants/views.py:ReadApiKeySerializer` -- never the hash. */
export interface ReadApiKey {
  id: number
  label: string
  prefix: string
  created_by: string | null
  created_at: string
  last_used_at: string | null
  expires_at: string | null
  revoked_at: string | null
}

export interface ReadApiKeyListResponse {
  keys: ReadApiKey[]
}

export interface IssueReadApiKeyRequest {
  label: string
  expires_in_days?: number | null
}

/** The raw key is present here, once, at issue -- never again afterwards. */
export interface IssuedReadApiKey {
  key: ReadApiKey
  raw: string
}

// -- audit trail ----------------------------------------------------------------

/** `backend/audit/serializers.py:AuditEventSerializer`. `before`/`after` are
 *  scalar-only by backend design (a masked value renders as the literal
 *  string `***`), so this never needs to describe anything nested. */
export interface AuditEvent {
  id: number
  created_at: string
  /** The actor's email at write time, not a live lookup -- a deleted or
   *  renamed account must not erase who acted. */
  actor: string
  action: string
  target_type: string
  target_id: string
  before: Record<string, string | number | boolean | null> | null
  after: Record<string, string | number | boolean | null> | null
  /** Null until plan 013's request-id middleware lands. */
  request_id: string | null
}

/** GET /settings/audit -- keyset-paginated, newest first. */
export interface AuditPage {
  events: AuditEvent[]
  /** Pass as `before` to fetch the next (older) page; null on the last one. */
  next_before: number | null
}

// -- auth ---------------------------------------------------------------------

/** Mirrors `accounts.auth_registry.resolve_realm`, which drives identifier-first
 *  login. NOTE: `backend/accounts/urls.py` is still an empty placeholder, so no
 *  route exposes this yet. `LoginView` degrades to the local-password branch
 *  when the realm call 404s. */
export interface RealmResponse {
  method: 'password' | 'sso'
  tenant: string | null
  provider?: string
  start_url?: string
  password_allowed?: boolean
  social?: string[]
}

/** `backend/accounts/views.py:SignupSerializer`. `organisation_name` matters
 *  only when `shape` is `'organisation'` -- a solo tenant's name is derived
 *  from the email address, server-side. */
export type TenantShape = 'solo' | 'organisation'

export interface SignupRequest {
  email: string
  password: string
  shape: TenantShape
  organisation_name?: string
}

/** POST /auth/signup, 201. Logs the account in immediately -- the SPA still
 *  has to call `session.load()` itself, since a bare 201 carries no session
 *  state of its own to merge in. */
export interface SignupResponse {
  email: string
  display_name: string
  tenant: string
}

/** `accounts.views.LoginView`/`SessionSerializer`. A password that checks
 *  out on an account with TOTP enabled returns the second shape instead of
 *  signing anyone in -- see `MfaVerifyRequest`/`docs` on `accounts.mfa`. */
export interface LoginSuccess {
  email: string
  display_name: string
}

export interface MfaRequired {
  mfa_required: true
}

export type LoginResponse = LoginSuccess | MfaRequired

export interface AcceptInvitationRequest {
  token: string
}

/** POST /invitations/accept, 201. `tenant` is nested here despite
 *  `AcceptInvitationResponseSerializer` declaring it a bare string -- see
 *  `onboarding/views.py:AcceptInvitationView.post`, which returns `_tenant(...)`. */
export interface AcceptInvitationResponse {
  tenant: TenantRef
  role: Role
}

/** GET /orgs/{slug}/cost-over-time -- mirrors analytics.queries.cost_over_time. */
export interface CostOverTimeResponse {
  granularity: 'day' | 'week' | 'month'
  group_by: 'model' | 'tool' | 'team' | 'none'
  unit: 'usd_micros'
  estimated: boolean
  /** Ordered; may end with '__other__' when the tail was folded. */
  series: string[]
  buckets: { bucket_start: string; values: Record<string, number> }[]
}

// -- model comparison -----------------------------------------------------
//
// GET /orgs/{slug}/model-compare?start=&end= -- analytics.queries.model_compare.
// Model grain only: no per-developer breakdown, no repo filter -- a repo-scoped
// version would need the same k-anonymity treatment REPOSITORY_SUMMARY_FOR_TEAM
// already carries, and nothing here has been checked against it yet.

export interface ModelCompareRow {
  /** `__other__` (`lib/series.ts`'s `OTHER`) folds every model below
   *  `min_requests`. */
  model: string
  requests: Metric
  sessions: Metric
  cost: Metric
  cost_per_session: Metric
  input_tokens: Metric
  output_tokens: Metric
  /** cache_read / (cache_read + input), 0-1. Excludes cache writes. */
  cache_hit_rate: Metric
  tool_calls_per_session: Metric
  /** Real tool_result outcomes, not accept/reject decisions -- see
   *  agg_session_tool_call, migration 0022. */
  tool_failure_rate: Metric
  /** Null when this tenant does not collect line-edit ranges. */
  edited_lines: Metric
  /** Null alongside edited_lines. */
  cost_per_edited_line: Metric
  avg_output_per_request: Metric
}

export interface ModelCompareResponse {
  results: ModelCompareRow[]
  /** A model must clear this many requests in the window to get its own row. */
  min_requests: number
  /** How many below-floor models were folded into the `__other__` row. */
  folded_models: number
}

// -- spend-flow Sankey ---------------------------------------------------------
//
// GET /orgs/{slug}/spend-flow -- mirrors analytics.queries.spend_flow. Two
// privacy-separated blocks, never merged client-side either: `person` carries
// per-mode suppression (`Scope.individuals_allowed`), `agent` carries none at
// all (docs/subject-model.md -- agent spend has no privacy floor).

export type SpendFlowNodeKind = 'model' | 'developer' | 'repo' | 'service'

/** `id` is `${kind}:${name}`, unique within its own flow's `nodes` -- see
 *  `lib/spendFlow.ts` for how a node id turns into an axis-appropriate
 *  `?model=`/`?repo=` filter on click. */
export interface SpendFlowNode {
  id: string
  kind: SpendFlowNodeKind
  label: string
  cost_usd_micros: number
}

export interface SpendFlowLink {
  source: string
  target: string
  cost_usd_micros: number
}

export interface SpendFlowGraph {
  nodes: SpendFlowNode[]
  links: SpendFlowLink[]
}

/** One mode of the person block. `suppressed` gates `developer_repo` on
 *  `Scope.individuals_allowed`; `model_repo` always carries `suppressed: false`. */
export interface SpendFlowMode extends SpendFlowGraph {
  suppressed: boolean
  reason?: string
  detail?: string
}

export interface SpendFlowResponse {
  unit: 'usd_micros'
  estimated: boolean
  window: { start: string; end: string }
  person: {
    model_repo: SpendFlowMode
    developer_repo: SpendFlowMode
  }
  /** No `suppressed` field anywhere in this block -- agent spend is not
   *  personal data (docs/subject-model.md). */
  agent: {
    service_model: SpendFlowGraph
    service_repo: SpendFlowGraph
  }
}

// -- FOCUS --------------------------------------------------------------------

export interface FocusColumn {
  name: string
  datatype: string
  level: 'Mandatory' | 'Conditional' | 'Recommended'
  nullable: boolean
}

/** Costs here are FOCUS decimals in `BillingCurrency`, not micros -- this is the
 *  one surface in the product where that is true, because the spec requires it. */
export interface FocusRow {
  ChargePeriodStart: string
  ChargePeriodEnd: string
  EffectiveCost: string | number
  BilledCost: string | number
  BillingCurrency: string
  ServiceName: string
  SkuId: string | null
  ResourceId: string | null
  x_TokenomicsInputTokens: number
  x_TokenomicsOutputTokens: number
  x_TokenomicsSubjectType: string
  x_TokenomicsTool: string
  x_TokenomicsPullRequest: number | null
  x_TokenomicsRepository: string | null
  x_TokenomicsAttributionMethod: string | null
  x_TokenomicsCostIsCalculated: boolean
  [column: string]: unknown
}

export interface FocusResponse {
  focus_version: string
  dataset: string
  schema: FocusColumn[]
  count: number
  limit: number
  offset: number
  results: FocusRow[]
}

// -- identity console -----------------------------------------------------

/** `backend/identity/views.py:PersonSerializer` -- the canonical person a
 *  proposal points at or a confirmation lands on. Not a login account:
 *  `identity.models.User` is "the measured person", a different table from
 *  the `accounts.User` a member signs in as. */
export interface IdentityPerson {
  id: number
  name: string
  primary_email: string
}

/** `backend/identity/views.py:UnresolvedSerializer.get_proposal` -- what a
 *  weak rung guessed, never applied on its own. `confidence` is the rung's
 *  own unrounded figure; render it as-is, not as a word chosen for it. */
export interface IdentityProposal {
  user: IdentityPerson
  method: string
  confidence: number
}

/** One account the resolution ladder declined to place, and the evidence it
 *  saw while trying. `backend/identity/views.py:UnresolvedSerializer`. */
export interface UnresolvedIdentity {
  account_id: number
  kind: string
  value: string
  source: string
  full_name: string
  first_seen_at: string
  last_seen_at: string
  attempts: number
  evidence: Record<string, unknown>
  /** Null when no weak rung had an opinion -- confirming then requires naming
   *  a user_id explicitly. */
  proposal: IdentityProposal | null
}

/** GET /orgs/{slug}/identity/unresolved --
 *  `backend/identity/views.py:UnresolvedListView`. Oldest first, capped at
 *  `page_size`; `total` is the queue's true length so a full page does not
 *  read as the whole of the problem. */
export interface UnresolvedListResponse {
  results: UnresolvedIdentity[]
  page_size: number
  total: number
}

/** POST .../unresolved/{id}/confirm, 200 --
 *  `backend/identity/views.py:ConfirmView`. A 409 (already linked elsewhere)
 *  arrives as an `ApiError` whose body carries `kept_user_id`/`rejected_user_id`
 *  alongside `detail`, not as this shape. */
export interface ConfirmResponse {
  account_id: number
  user: IdentityPerson
  method: string
  confirmed: boolean
}

/** `backend/identity/views.py:DomainSerializer`. Adding a domain does not
 *  verify it -- `verified_at` stays null, and the local-part rung only
 *  reasons about rows where `is_verified` is true. */
export interface VerifiedDomain {
  id: number
  domain: string
  verified_at: string | null
  is_verified: boolean
}

export interface DomainListResponse {
  results: VerifiedDomain[]
}

/** PATCH body shared by `.../settings/developers/{id}/reporting` and
 *  `.../settings/me/reporting`. */
export interface ReportingPatch {
  excluded_from_reporting: boolean
}

/** `backend/tenants/views.py:ReportingSerializer` -- the response both
 *  reporting-objection endpoints return. */
export interface ReportingStatus {
  id: number
  display_name: string
  excluded_from_reporting: boolean
}

// -- errors -------------------------------------------------------------------

export interface ApiErrorBody {
  detail?: string
  [field: string]: unknown
}

/** Spend per repository and developer, across every branch -- with or
 *  without a pull request. `pull_requests` of 0 is the interesting case: real
 *  work that the per-PR page cannot show at all. */
export interface RepositoryContributor {
  developer_id: string
  user_email: string
  /* Empty unless the organisation supplied one; the UI falls back to initials. */
  avatar_url: string
}

export interface RepositoryRow {
  repo_key: string
  /* Biggest spender first, capped. Empty under a team-only policy. */
  developers: RepositoryContributor[]
  /* Everyone on the repository, not just those named above -- the "+N" uses this. */
  developer_count: number
  sessions: number
  requests: number
  pull_requests: number
  models: string[]
  cost: Metric
  input_tokens: Metric
  output_tokens: Metric
  cache_read_tokens: Metric
}

export interface RepositoryListResponse {
  results: RepositoryRow[]
}

export interface Contributor {
  developer_id: string
  user_email: string
  /* Empty unless the organisation supplied one; the UI falls back to initials. */
  avatar_url: string
  models: string[]
  requests: number
  billed_cost: Metric
  seat_covered_cost: Metric
  tokens: Metric
  on_seat: boolean
}

/** Files an agent edited against files the change touched. Files, not lines:
 *  we never collect code content, and the only lines-of-code signal any vendor
 *  publishes is per developer per day, which cannot be placed on a PR. */
export interface AiFileShare {
  touched_files: number
  changed_files: number | null
  share: number | null
  approximate: boolean
}

export interface SubjectDetailResponse {
  repo_key: string
  pr_number: number | null
  contributors: Contributor[]
  models: string[]
  /** Money that was actually invoiced. */
  billed_cost: Metric
  /** What the same work would have cost at API rates — the saving when
   *  everyone involved is on a subscription seat. */
  seat_covered_cost: Metric
  everyone_on_seats: boolean
  tokens: { total: Metric; input: Metric; output: Metric; cache_read: Metric }
  requests: number
  ai_files: AiFileShare
}

// -- session detail (stats strip / context meter / turn timeline) ------------

/** `backend/analytics/sessions.py`'s five token buckets, always present. */
export interface SessionTokenTotals {
  uncached_input: Metric
  cache_read: Metric
  cache_write: Metric
  output: Metric
  reasoning: Metric
}

export interface SessionToolCall {
  name: string
  tool_ms: number
  success: boolean
}

/** One step (structured agents) or one request (a flat agent that reports no
 *  turn/step at all -- see `backend/analytics/sessions.py:_flat_panel`, where
 *  `turn`/`step` are always 0 and `provider` is always ''). */
export interface SessionTimelineEntry {
  turn: number
  step: number
  model: string | null
  provider: string
  llm_ms: number
  /** Omitted when the agent reports no first-token event for this step. */
  ttft_ms?: number
  tool_calls: SessionToolCall[]
  tokens: Record<string, number>
  ts: string | null
}

/** Present only when the agent reports a context window at all. */
export interface SessionContext {
  window: Metric
  pressure_tokens: Metric
}

/** GET /orgs/{slug}/sessions/{session_id} -- `backend/analytics/views.py:SessionDetailView`.
 *
 * `suppressed`/`reason` mirror `DeveloperListResponse`: set when the caller may
 * not see this session's developer's figures (GDPR self-access carve-out
 * failed and the tenant's policy hides individuals). The shape never changes --
 * every `Metric` is still present, just zeroed -- except `timeline`, which is
 * emptied outright because its entries carry bare numbers, not `Metric`
 * envelopes, so there is nothing to mark suppressed on them. */
export interface SessionPanelResponse {
  session_id: string
  repo_key: string | null
  branch: string | null
  tool: string
  models: string[]
  started_at: string | null
  ended_at: string | null
  turns: Metric
  steps: Metric
  requests: Metric
  llm_ms: Metric
  /** Omitted when no agent step reports a first-token event. */
  ttft_ms?: Metric
  /** Omitted when no agent step reports one. */
  decode_ms?: Metric
  tool_ms: Metric
  tokens: SessionTokenTotals
  /** Omitted when the agent never reports a context window. */
  context?: SessionContext
  timeline: SessionTimelineEntry[]
  suppressed: boolean
  reason?: string
}

// -- session list (a subject's sessions -- SubjectDetailView / repository detail) --

/** One row of `GET /orgs/{slug}/sessions` -- `backend/analytics/views.py:SessionListView`. */
export interface SessionRow {
  session_id: string
  tool: string
  developer_id: string
  started_at: string
  ended_at: string
  models: string[]
  requests: Metric
  tokens_total: Metric
  cost_usd_derived_micros: Metric
}

/** `suppressed`/`reason` mirror `SessionPanelResponse`: the shape never
 *  changes, only whether `sessions` is populated. A session names exactly one
 *  developer, so this follows the session-detail access rule rather than the
 *  group-size floor other list responses use -- see `SessionListView`. */
export interface SessionListResponse {
  sessions: SessionRow[]
  suppressed: boolean
  reason?: string
}

// -- code host installations (backend/vcs/{serializers,views}.py) -------------

export type VcsProvider = 'github' | 'gitlab' | 'bitbucket'

/** `InstallationSerializer` -- never a credential or secret field. */
export interface Installation {
  id: number
  provider: VcsProvider
  external_id: string
  display_name: string
  created_at: string
  last_synced_at: string | null
  last_error: string
  repository_count: number
}

export interface InstallationListResponse {
  installations: Installation[]
}

/** The Bitbucket/GitLab-token connect form. GitHub only ever arrives through
 *  the App install callback -- see `vcs.views.InstallationListCreateView`. */
export interface InstallationCreateRequest {
  provider: 'gitlab' | 'bitbucket'
  external_id: string
  credentials: string
  display_name?: string
}

/** Returned once, from create and from rotate-secret. There is nothing to
 *  decrypt it back into after this response. */
export interface InstallationCreated {
  installation: Installation
  webhook_secret: string | null
  webhook_url: string
}

export interface WebhookSecret {
  webhook_secret: string
}

export interface InstalledRepository {
  id: number
  repo_key: string
  default_branch: string
  pull_request_count: number
}

export interface InstallationRepositoriesResponse {
  repositories: InstalledRepository[]
}

/** `GET settings/installations/{provider}/start` -- the SPA opens the
 *  returned URL itself (`window.open`) rather than following a redirect. */
export interface InstallStartResponse {
  url: string
}

/** What to paste into the provider's own App/webhook settings --
 *  `GET settings/installations/providers`. */
export interface ProviderDescriptor {
  provider: VcsProvider
  webhook_url: string
  callback_url: string
  configured: boolean
}

export interface ProviderDescriptorListResponse {
  providers: ProviderDescriptor[]
}

// -- notifications (backend/notifications) ---------------------------------------

export type NotificationTargetKind = 'email' | 'webhook' | 'slack'

export interface NotificationTarget {
  id: number
  kind: NotificationTargetKind
  address: string
  has_secret: boolean
  created_at: string
  revoked_at: string | null
}

export interface NotificationTargetListResponse {
  targets: NotificationTarget[]
}

export interface CreateNotificationTargetRequest {
  kind: NotificationTargetKind
  address: string
  secret?: string
}

export type BudgetScopeKind = 'org' | 'team' | 'repo' | 'developer'
export type BudgetWindow = 'day' | 'week' | 'month'

export interface BudgetRule {
  id: number
  scope_kind: BudgetScopeKind
  scope_key: string
  window: BudgetWindow
  threshold_usd_micros: number
  target: number
  enabled: boolean
  last_fired_at: string | null
  created_at: string
}

export interface BudgetRuleListResponse {
  rules: BudgetRule[]
}

export interface CreateBudgetRuleRequest {
  scope_kind: BudgetScopeKind
  scope_key: string
  window: BudgetWindow
  threshold_usd_micros: number
  target: number
  enabled: boolean
}

export interface BudgetRulePatch {
  threshold_usd_micros?: number
  enabled?: boolean
  target?: number
}

export interface BudgetRuleTestResponse {
  success: boolean
  error: string
}

/** `notifications.serializers.NotificationLogSerializer`. */
export interface NotificationLogEntry {
  id: number
  kind: 'digest' | 'budget_alert' | 'test'
  target_label: string
  sent_at: string
  success: boolean
  error: string
  payload_digest: string
}

export interface NotificationLogPage {
  events: NotificationLogEntry[]
  next_before: number | null
}

// -- billing (backend/billing) ------------------------------------------------

export type BillingSubscriptionStatus = 'trialing' | 'active' | 'past_due' | 'cancelled'

export interface BillingPlan {
  code: string
  name: string
  seat_price_micros: number
  included_requests_per_seat: number
  overage_price_micros_per_100k: number
}

/** `billing.serializers.BillingResponseSerializer`. Seat/request counts are
 *  `Metric` envelopes -- invariant 6 -- because "no meter row yet" (never
 *  measured) and "measured zero" are different facts, and only the envelope
 *  can say which. */
export interface BillingResponse {
  plan: BillingPlan | null
  status: BillingSubscriptionStatus | null
  trial_ends_at: string | null
  current_period_start: string | null
  current_period_end: string | null
  seat_limit: number | null
  seats_used: Metric
  requests_used: Metric
  requests_included: Metric
  meter_closed: boolean
}

// -- account security (backend/accounts: mfa, sessions, lockout) --------------

export interface MfaStatus {
  totp_enabled: boolean
}

/** `POST /auth/mfa/totp/activate`, first call (no `code`): a provisioning
 *  secret to render as a manual-entry string and an `otpauth://` URI --
 *  see accounts.mfa's module docstring for why this is text, not a QR image. */
export interface TotpProvisioning {
  enabled: boolean
  secret?: string
  otpauth_url?: string
}

export interface ChangePasswordRequest {
  current_password: string
  new_password: string
}

export interface UserSessionRow {
  id: number
  created_at: string
  last_seen_at: string
  user_agent: string
  ip_address: string | null
  current: boolean
}

/** `GET /auth/sessions` -- not `SessionListResponse` above, which is
 *  `analytics.sessions`'s per-tenant activity list, a different resource. */
export interface UserSessionListResponse {
  sessions: UserSessionRow[]
}

// -- recommendations (backend/recommendations) ---------------------------------
// Grain is org/team/repo/model/seat only -- `subject_kind` has no `developer`
// member, by construction (CLAUDE.md invariant 8: nothing here is person-grain,
// so there is nothing to suppress).

export type RecommendationKind =
  | 'unpriced_models'
  | 'cache_bloat'
  | 'cost_outlier'
  | 'model_mix'
  | 'context_heavy'
  | 'idle_seats'

export type RecommendationSubjectKind = 'org' | 'team' | 'repo' | 'model' | 'seat'

export type RecommendationBasis = 'measured' | 'estimated'

/** `open`/`acknowledged`/`dismissed` are the only values `POST .../status`
 *  accepts -- `informational` is a detector's own terminal state, set only by
 *  `recommendations.engine.evaluate`, never by this API. */
export type RecommendationStatus = 'open' | 'acknowledged' | 'dismissed' | 'informational'

export type RecommendationVerdict =
  'pending' | 'realized' | 'partial' | 'no_effect' | 'not_measurable'

/** `recommendations.serializers.recommendation_to_dict`. */
export interface Recommendation {
  id: number
  kind: RecommendationKind
  subject_kind: RecommendationSubjectKind
  subject_key: string
  window_start: string
  window_end: string
  basis: RecommendationBasis
  estimated_savings: Metric
  evidence: Record<string, unknown>
  status: RecommendationStatus
  verdict: RecommendationVerdict
  realized_savings: Metric | null
  measured_at: string | null
  created_at: string
}

export interface RecommendationListResponse {
  summary: { measured: number; estimated: number }
  recommendations: Recommendation[]
}

export interface RecommendationStatusPatch {
  status: 'open' | 'acknowledged' | 'dismissed'
}

export interface RecommendationTestRequest {
  target: number
}

export interface RecommendationTestResponse {
  success: boolean
  error: string
}

// -- vendor plans (backend/pricing) --------------------------------------------
//
// A declared vendor *subscription* contract ("40 Claude Max seats, EUR
// 90/seat/month, cycle resets on the 15th") -- distinct from a `SeatPrice`,
// which is Tokenomics's own costing input. Nothing here feeds a price; it exists to
// show how a subscription's own billing cycle is tracking.

/** `pricing.serializers.plan_to_dict`. */
export interface VendorPlan {
  id: number
  provider: string
  label: string
  seats: number
  /** Per seat, per month, in the vendor's own cycle -- not a calendar month. */
  monthly_price_micros: number
  /** The vendor's cycle anchor day of month, clamped 1-28. */
  reset_day: number
  created_at: string
}

export interface VendorPlanListResponse {
  plans: VendorPlan[]
}

export interface CreateVendorPlanRequest {
  provider: string
  label: string
  seats: number
  monthly_price_micros: number
  reset_day: number
}

export interface VendorPlanPatch {
  provider?: string
  label?: string
  seats?: number
  monthly_price_micros?: number
  reset_day?: number
}

/** `pricing.cycles.cycle_bounds`'s window, as rendered by the API: `end` is
 *  exclusive, so a display like "Aug 15 - Sep 14" subtracts a day from it. */
export interface VendorPlanCycle {
  start: string
  end: string
  /** 1-indexed day of the cycle ("day 18 of 31"). */
  day: number
  days: number
}

/** `pricing.cycles.Pace`, as rendered by the API. `null` -- never a
 *  fabricated value -- whenever `pricing.cycles.pace`'s honesty guards have
 *  nothing defensible to say yet (under 3% of the cycle elapsed, the plan
 *  already over its price, or a non-finite reading). */
export interface VendorPlanPace {
  expected_fraction: number
  delta_fraction: number
  projected_at_cycle_end_fraction: number
  /** Only set once the projection overflows on a cycle longer than 6 hours --
   *  every real vendor cycle, but the guard survives the port regardless. */
  exhausts_at: string | null
}

/** One plan's current vendor cycle. `pricing.views._plan_usage`. */
export interface VendorPlanUsage extends VendorPlan {
  cycle: VendorPlanCycle
  /** seats * monthly_price_micros -- measured, not derived from tokens. */
  plan_cost: Metric
  /** Subscription-billed spend inside the cycle window -- estimated. */
  cycle_spend: Metric
  /** Projected cycle-end spend, or `null` when the pace guards say there is
   *  nothing defensible to project yet. */
  projected: Metric | null
  pace: VendorPlanPace | null
}

export interface VendorPlanUsageResponse {
  plans: VendorPlanUsage[]
}

// -- quota -----------------------------------------------------------------
//
// GET /orgs/{slug}/quota -- backend/quota/{views,queries}.py. Best-effort:
// `agent/readers/quota_probe.py` reads each vendor's own undocumented usage
// endpoint on a schedule (see docs/local-readers.md); a tenant whose fleet
// has not run the probe yet gets an empty `snapshots` list, not an error.

export type QuotaWindowKind = 'five_hour' | 'weekly' | 'monthly' | 'credits'

/** `backend/quota/pace.py`'s guarded linear projection -- its own module,
 *  not `pricing.cycles.pace`'s (that one paces a vendor plan's price, this
 *  one paces a vendor's own rate-limit window). `null` from the API
 *  whenever the guards have nothing defensible to say yet. */
export interface QuotaPace {
  expected_fraction: number
  delta_fraction: number
  projected_at_reset: number
  exhausts_at: string | null
}

/** One (provider, window_kind)'s most recently reported reading.
 *
 * `used`/`limit` are native to the provider, per
 * `clickhouse/migrations/0029_quota_snapshot.sql`: percentage points (0-100,
 * `limit.value === 100`) for every rate-limited window, raw balance/allowance
 * units for `credits` -- never a fraction pre-divided on the way in, so this
 * type does not normalise the two either. */
export interface QuotaSnapshot {
  provider: string
  window_kind: QuotaWindowKind
  used: Metric
  limit: Metric
  resets_at: string | null
  captured_at: string | null
  source: string
  pace: QuotaPace | null
}

export interface QuotaResponse {
  snapshots: QuotaSnapshot[]
}
