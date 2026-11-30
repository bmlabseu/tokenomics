/* TanStack Query bindings for the product API.
 *
 * Every key starts with the tenant slug so switching organisation cannot serve
 * one tenant's cache to another, and the window follows so a date change is a
 * new key rather than a mutation of an existing one. */

import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { computed, type MaybeRefOrGetter, toValue } from 'vue'

import { api, buildQuery, orgPath, request } from './client'
import type {
  AgentListResponse,
  AttributionRuleSetResponse,
  AuditPage,
  BudgetRule,
  BudgetRuleListResponse,
  BudgetRulePatch,
  BillingResponse,
  BudgetRuleTestResponse,
  ChangePasswordRequest,
  ConfirmResponse,
  CreateBudgetRuleRequest,
  CreateNotificationTargetRequest,
  CreateVendorPlanRequest,
  ConnectorCreateRequest,
  ConnectorConnection,
  ConnectorListResponse,
  ConnectorProbeResponse,
  DataPolicy,
  DataPolicyPatch,
  DeveloperListResponse,
  CostOverTimeResponse,
  DomainListResponse,
  FocusResponse,
  IngestKey,
  InstallationCreateRequest,
  InstallationCreated,
  InstallationListResponse,
  InstallationRepositoriesResponse,
  InstallStartResponse,
  InvitationListResponse,
  InvitationResponse,
  InviteMemberRequest,
  IssueReadApiKeyRequest,
  IssuedReadApiKey,
  Member,
  MemberListResponse,
  MemberUpdate,
  MfaStatus,
  ModelCompareResponse,
  NotificationLogPage,
  NotificationTarget,
  NotificationTargetListResponse,
  OverviewResponse,
  PeriodCloseRequest,
  PeriodCloseResponse,
  PeriodListResponse,
  ProviderDescriptorListResponse,
  PullRequestListResponse,
  QuotaResponse,
  ReadApiKeyListResponse,
  RecommendationListResponse,
  RecommendationStatusPatch,
  RecommendationTestRequest,
  RecommendationTestResponse,
  ReconciliationResponse,
  ReportingPatch,
  ReportingStatus,
  RepositoryListResponse,
  SeatListResponse,
  SessionListResponse,
  SessionPanelResponse,
  SpendFlowResponse,
  SubjectDetailResponse,
  SetupResponse,
  TeamListResponse,
  TeamOptionListResponse,
  ToolAcceptanceResponse,
  TotpProvisioning,
  UnresolvedListResponse,
  UserSessionListResponse,
  VcsProvider,
  VendorPlan,
  VendorPlanListResponse,
  VendorPlanPatch,
  VendorPlanUsageResponse,
  VerifiedDomain,
  VerifyResponse,
  WebhookSecret,
} from './types'

export interface Window {
  slug: MaybeRefOrGetter<string>
  start: MaybeRefOrGetter<string>
  end: MaybeRefOrGetter<string>
}

function windowKey(w: Window) {
  return computed(() => [toValue(w.slug), toValue(w.start), toValue(w.end)] as const)
}

function windowQuery(w: Window): string {
  return buildQuery({
    start: toValue(w.start),
    end: toValue(w.end),
    // Bucketing is the server's job so the chart never re-buckets in the
    // browser and disagrees with the totals beside it.
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  })
}

const enabled = (w: Window) => computed(() => Boolean(toValue(w.slug)))

export function useOverview(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['overview', ...key.value]),
    queryFn: () =>
      api.get<OverviewResponse>(orgPath(toValue(w.slug), `overview${windowQuery(w)}`)),
    enabled: enabled(w),
  })
}

export function useRepositories(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['repositories', ...key.value]),
    queryFn: () =>
      api.get<RepositoryListResponse>(orgPath(toValue(w.slug), `repositories${windowQuery(w)}`)),
    enabled: enabled(w),
  })
}

export function useSpendFlow(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['spend-flow', ...key.value]),
    queryFn: () =>
      api.get<SpendFlowResponse>(orgPath(toValue(w.slug), `spend-flow${windowQuery(w)}`)),
    enabled: enabled(w),
  })
}

/** Model grain, not developer grain -- `analytics.queries.model_compare`
 *  takes no `Scope` at all (CLAUDE.md: person-level suppression does not
 *  apply to a model name), so unlike most of this file there is no filter
 *  parameter to thread through. */
export function useModelCompare(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['model-compare', ...key.value]),
    queryFn: () =>
      api.get<ModelCompareResponse>(orgPath(toValue(w.slug), `model-compare${windowQuery(w)}`)),
    enabled: enabled(w),
  })
}

export function useSubjectDetail(
  w: Window,
  repoKey: MaybeRefOrGetter<string>,
  pr?: MaybeRefOrGetter<number | null>,
) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => [
      'subject-detail',
      toValue(repoKey),
      toValue(pr) ?? '',
      ...key.value,
    ]),
    queryFn: () => {
      const repo = toValue(repoKey)
      const number = toValue(pr)
      const path = number ? `pull-requests/${number}/${repo}` : `repositories/${repo}`
      return api.get<SubjectDetailResponse>(orgPath(toValue(w.slug), `${path}${windowQuery(w)}`))
    },
    enabled: computed(() => Boolean(toValue(repoKey)) && enabled(w).value),
  })
}

/** No date window: a session's own timeline decides its span, not the page's
 *  range control -- the panel is the same session whatever dates are showing. */
export function useSessionDetail(
  slug: MaybeRefOrGetter<string>,
  sessionId: MaybeRefOrGetter<string>,
) {
  return useQuery({
    queryKey: computed(() => ['session-detail', toValue(slug), toValue(sessionId)]),
    queryFn: () =>
      api.get<SessionPanelResponse>(
        orgPath(toValue(slug), `sessions/${encodeURIComponent(toValue(sessionId))}`),
      ),
    enabled: computed(() => Boolean(toValue(slug)) && Boolean(toValue(sessionId))),
  })
}

/** A subject's sessions -- the repository/PR page filters by `repoKey`, a
 *  developer page would filter by `developerId`. Neither is required: an
 *  empty filter is "every session I may see", the same default the view
 *  layer applies (`SessionListView`). */
export interface SessionListFilter {
  developerId?: MaybeRefOrGetter<string | null | undefined>
  repoKey?: MaybeRefOrGetter<string | null | undefined>
  /** Sessions ever linked to this pull request (`session_pr_link`, not
   *  which PR a given moment falls into -- that placement is the ASOF join's
   *  job, not this list's). The PR route on SubjectDetailView passes this;
   *  the repo route does not. */
  prNumber?: MaybeRefOrGetter<number | null | undefined>
}

export function useSessionList(w: Window, filter: SessionListFilter = {}) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => [
      'session-list',
      toValue(filter.developerId) ?? '',
      toValue(filter.repoKey) ?? '',
      toValue(filter.prNumber) ?? '',
      ...key.value,
    ]),
    queryFn: () => {
      const query = buildQuery({
        start: toValue(w.start),
        end: toValue(w.end),
        developer_id: toValue(filter.developerId),
        repo_key: toValue(filter.repoKey),
        pr_number: toValue(filter.prNumber),
      })
      return api.get<SessionListResponse>(orgPath(toValue(w.slug), `sessions${query}`))
    },
    enabled: enabled(w),
  })
}

export function usePullRequests(w: Window, offset: MaybeRefOrGetter<number> = 0) {
  const key = windowKey(w)
  return useQuery({
    // `offset` is part of the key: paging is a different page of data, not a
    // mutation of the same cache entry, and a stale first page must not render
    // under a changed offset while the new one is in flight.
    queryKey: computed(() => ['pull-requests', toValue(offset), ...key.value]),
    queryFn: () => {
      const query = buildQuery({
        start: toValue(w.start),
        end: toValue(w.end),
        tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
        // Only send an offset when there is one, so the first page carry no
        // paging parameter at all.
        offset: toValue(offset),
      })
      return api.get<PullRequestListResponse>(orgPath(toValue(w.slug), `pull-requests${query}`))
    },
    enabled: enabled(w),
  })
}

export function useSeats(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['seats', ...key.value]),
    queryFn: () => api.get<SeatListResponse>(orgPath(toValue(w.slug), `seats${windowQuery(w)}`)),
    enabled: enabled(w),
  })
}

// -- connectors + reconciliation ----------------------------------------------

export function useConnectors(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['connectors', toValue(slug)]),
    queryFn: () => api.get<ConnectorListResponse>(orgPath(toValue(slug), 'settings/connectors')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

/** The response never carries the credential back -- a fresh row from the
 *  backend is exactly what a refetch would return, so invalidating rather than
 *  writing the response into the cache keeps this one query shape. */
export function useCreateConnector(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: ConnectorCreateRequest) =>
      api.post<ConnectorConnection>(orgPath(toValue(slug), 'settings/connectors'), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['connectors', toValue(slug)] }),
  })
}

export function useDeleteConnector(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (provider: string) =>
      request<void>(orgPath(toValue(slug), `settings/connectors/${provider}`), {
        method: 'DELETE',
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['connectors', toValue(slug)] }),
  })
}

/** Never invalidates `connectors` -- a probe never changes what is stored, so
 *  there is nothing about the connector list this could make stale. */
export function useProbeConnector(slug: MaybeRefOrGetter<string>) {
  return useMutation({
    mutationFn: ({
      provider,
      ...body
    }: { provider: string } & Omit<ConnectorCreateRequest, 'provider'>) =>
      api.post<ConnectorProbeResponse>(
        orgPath(toValue(slug), `connectors/${provider}/probe`),
        body,
      ),
  })
}

export function useReconciliation(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['reconciliation', ...key.value]),
    queryFn: () =>
      api.get<ReconciliationResponse>(
        orgPath(toValue(w.slug), `settings/connectors/reconciliation${windowQuery(w)}`),
      ),
    enabled: enabled(w),
  })
}

export function useDevelopers(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['developers', ...key.value]),
    queryFn: () =>
      api.get<DeveloperListResponse>(orgPath(toValue(w.slug), `developers${windowQuery(w)}`)),
    enabled: enabled(w),
  })
}

export function useTeams(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['teams', ...key.value]),
    queryFn: () => api.get<TeamListResponse>(orgPath(toValue(w.slug), `teams${windowQuery(w)}`)),
    enabled: enabled(w),
  })
}

export function useAgents(
  w: Window,
  environment: MaybeRefOrGetter<string | null> = null,
  team: MaybeRefOrGetter<string | null> = null,
) {
  const key = windowKey(w)
  return useQuery({
    // The filters are part of the key, the same way pull-requests' `offset`
    // is: a filter change is a different slice of data, not a mutation of the
    // unfiltered one, so a stale unfiltered response must not render under a
    // newly-applied filter while the filtered request is in flight.
    queryKey: computed(() => ['agents', toValue(environment), toValue(team), ...key.value]),
    queryFn: () => {
      const query = buildQuery({
        start: toValue(w.start),
        end: toValue(w.end),
        tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
        environment: toValue(environment) || undefined,
        team: toValue(team) || undefined,
      })
      return api.get<AgentListResponse>(orgPath(toValue(w.slug), `agents${query}`))
    },
    enabled: enabled(w),
  })
}

export function useToolAcceptance(w: Window) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['tool-acceptance', ...key.value]),
    queryFn: () =>
      api.get<ToolAcceptanceResponse>(
        orgPath(toValue(w.slug), `tool-acceptance${windowQuery(w)}`),
      ),
    enabled: enabled(w),
  })
}

/** The hero series comes from the FOCUS dataset, not from analytics: there is
 *  no time-series endpoint on the analytics API, and FOCUS carries the one
 *  thing a cost-over-time chart needs that the rollups do not -- a per-charge
 *  date. `count` is returned alongside so the chart can say so when the page
 *  does not cover the window. */
export const FOCUS_CHART_LIMIT = 10_000

export function useCostOverTime(w: Window, groupBy = 'model') {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['cost-over-time', groupBy, ...key.value]),
    queryFn: () =>
      api.get<CostOverTimeResponse>(
        orgPath(
          toValue(w.slug),
          `cost-over-time${buildQuery({
            start: toValue(w.start),
            end: toValue(w.end),
            group_by: groupBy,
          })}`,
        ),
      ),
    enabled: enabled(w),
    staleTime: 60_000,
  })
}

export function useFocusPage(w: Window, limit = FOCUS_CHART_LIMIT) {
  const key = windowKey(w)
  return useQuery({
    queryKey: computed(() => ['focus', limit, ...key.value]),
    queryFn: () =>
      api.get<FocusResponse>(
        orgPath(
          toValue(w.slug),
          `focus${buildQuery({ start: toValue(w.start), end: toValue(w.end), limit })}`,
        ),
      ),
    enabled: enabled(w),
    staleTime: 60_000,
  })
}

// -- onboarding ---------------------------------------------------------------

export function useSetup(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['setup', toValue(slug)]),
    queryFn: () => api.get<SetupResponse>(orgPath(toValue(slug), 'onboarding/setup')),
    enabled: computed(() => Boolean(toValue(slug))),
    // The ingest key is minted per call in some configurations; refetching on
    // window focus would swap the snippet under someone mid-copy.
    refetchOnWindowFocus: false,
  })
}

/** Polls until the first event lands. The interval comes from the response
 *  (`poll_after_seconds`) so the backend decides the cadence. */
export function useVerify(slug: MaybeRefOrGetter<string>, active: MaybeRefOrGetter<boolean>) {
  return useQuery({
    queryKey: computed(() => ['verify', toValue(slug)]),
    queryFn: () => api.post<VerifyResponse>(orgPath(toValue(slug), 'onboarding/verify')),
    enabled: computed(() => Boolean(toValue(slug)) && toValue(active)),
    refetchInterval: (query) => {
      const data = query.state.data as VerifyResponse | undefined
      if (!data || data.status === 'ok') return false
      return Math.max(2, data.poll_after_seconds) * 1000
    },
  })
}

export function useRotateKey(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: () => api.post<IngestKey>(orgPath(toValue(slug), 'onboarding/key')),
    // The plaintext key lives only in this response -- invalidating and
    // refetching `setup` would show the placeholder instead, losing the
    // value the developer just asked to see. Write it into the cache in
    // place so the page keeps rendering it until the developer leaves.
    onSuccess: (data) => {
      client.setQueryData<SetupResponse>(['setup', toValue(slug)], (old) =>
        old ? { ...old, ingest_key: data } : old,
      )
    },
  })
}

// -- settings -----------------------------------------------------------------

export function useDataPolicy(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['data-policy', toValue(slug)]),
    queryFn: () => api.get<DataPolicy>(orgPath(toValue(slug), 'settings/policy')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

/** Writes the returned policy straight into the cache rather than invalidating.
 *
 * The response is the row as it now stands, so a refetch would ask for what we
 * are already holding -- and in the gap the switch would flip back to its old
 * position and then forward again, which reads as the save having failed. */
export function useUpdateDataPolicy(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (patch: DataPolicyPatch) =>
      api.patch<DataPolicy>(orgPath(toValue(slug), 'settings/policy'), patch),
    onSuccess: (policy) => client.setQueryData(['data-policy', toValue(slug)], policy),
  })
}

/** One page of `AuditListView`. `before` is an event id, not an offset -- a
 *  new row landing between two page loads must not shift what "page 2" means,
 *  which an offset would let happen. */
export interface AuditLogFilter {
  limit?: MaybeRefOrGetter<number>
  before?: MaybeRefOrGetter<number | null | undefined>
  action?: MaybeRefOrGetter<string | null | undefined>
}

export function useAuditLog(slug: MaybeRefOrGetter<string>, filter: AuditLogFilter = {}) {
  return useQuery({
    queryKey: computed(() => [
      'audit-log',
      toValue(slug),
      toValue(filter.limit) ?? '',
      toValue(filter.before) ?? '',
      toValue(filter.action) ?? '',
    ]),
    queryFn: () => {
      const query = buildQuery({
        limit: toValue(filter.limit),
        before: toValue(filter.before),
        action: toValue(filter.action),
      })
      return api.get<AuditPage>(orgPath(toValue(slug), `settings/audit${query}`))
    },
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

// -- monthly close ---------------------------------------------------------------

export function usePeriods(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['periods', toValue(slug)]),
    queryFn: () => api.get<PeriodListResponse>(orgPath(toValue(slug), 'periods')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

/** Invalidates rather than writing into the cache: a dry run returns a
 *  `CloseCheck`, not a `PeriodRow`, so there is no single shape to write back
 *  for both outcomes -- and a real close changes `next_closable` too, which
 *  a single-row cache write could not reach. */
export function useClosePeriod(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ period, ...body }: { period: string } & PeriodCloseRequest) =>
      api.post<PeriodCloseResponse>(orgPath(toValue(slug), `periods/${period}/close`), body),
    onSuccess: (_data, { dry_run }) => {
      if (!dry_run) client.invalidateQueries({ queryKey: ['periods', toValue(slug)] })
    },
  })
}

export function useAttributionRules(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['attribution-rules', toValue(slug)]),
    queryFn: () =>
      api.get<AttributionRuleSetResponse>(orgPath(toValue(slug), 'attribution/rules')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

// -- members and invitations ---------------------------------------------------

/** The team_lead assignment picker's options -- not the analytics `teams`
 *  rollup, which keys by the OTel `team.id` string, not this model's pk. */
export function useTeamOptions(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['team-options', toValue(slug)]),
    queryFn: () => api.get<TeamOptionListResponse>(orgPath(toValue(slug), 'settings/teams')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useMembers(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['members', toValue(slug)]),
    queryFn: () => api.get<MemberListResponse>(orgPath(toValue(slug), 'settings/members')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useInviteMember(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: InviteMemberRequest) =>
      api.post<InvitationResponse>(orgPath(toValue(slug), 'settings/members/invite'), body),
    // A new invitation does not change `members` -- it changes the pending
    // list, which is a different query entirely until someone accepts it.
    onSuccess: () => client.invalidateQueries({ queryKey: ['invitations', toValue(slug)] }),
  })
}

export function useUpdateMember(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: MemberUpdate & { id: number }) =>
      api.patch<Member>(orgPath(toValue(slug), `settings/members/${id}`), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['members', toValue(slug)] }),
  })
}

export function useRemoveMember(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `settings/members/${id}`), { method: 'DELETE' }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['members', toValue(slug)] }),
  })
}

export function useInvitations(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['invitations', toValue(slug)]),
    queryFn: () =>
      api.get<InvitationListResponse>(orgPath(toValue(slug), 'settings/members/invitations')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useRevokeInvitation(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `settings/members/invitations/${id}`), {
        method: 'DELETE',
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['invitations', toValue(slug)] }),
  })
}

// -- read API keys (the BI credential) -----------------------------------------

export function useApiKeys(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['api-keys', toValue(slug)]),
    queryFn: () => api.get<ReadApiKeyListResponse>(orgPath(toValue(slug), 'settings/api-keys')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useCreateApiKey(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: IssueReadApiKeyRequest) =>
      api.post<IssuedReadApiKey>(orgPath(toValue(slug), 'settings/api-keys'), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['api-keys', toValue(slug)] }),
  })
}

export function useRevokeApiKey(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `settings/api-keys/${id}`), { method: 'DELETE' }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['api-keys', toValue(slug)] }),
  })
}

// -- identity console -----------------------------------------------------

export function useUnresolved(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['unresolved', toValue(slug)]),
    queryFn: () => api.get<UnresolvedListResponse>(orgPath(toValue(slug), 'identity/unresolved')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useConfirmIdentity(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ accountId, userId }: { accountId: number; userId?: number }) =>
      api.post<ConfirmResponse>(
        orgPath(toValue(slug), `identity/unresolved/${accountId}/confirm`),
        userId === undefined ? {} : { user_id: userId },
      ),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['unresolved', toValue(slug)] })
      // A confirmed account starts landing on its person from the next
      // enrichment onwards, and the developers list is exactly where that
      // would first become visible.
      client.invalidateQueries({ queryKey: ['developers'] })
    },
  })
}

export function useUnlinkAccount(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (accountId: number) =>
      request<void>(orgPath(toValue(slug), `identity/accounts/${accountId}/link`), {
        method: 'DELETE',
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['unresolved', toValue(slug)] })
      client.invalidateQueries({ queryKey: ['developers'] })
    },
  })
}

export function useDomains(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['identity-domains', toValue(slug)]),
    queryFn: () => api.get<DomainListResponse>(orgPath(toValue(slug), 'identity/domains')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useAddDomain(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (domain: string) =>
      api.post<VerifiedDomain>(orgPath(toValue(slug), 'identity/domains'), { domain }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['identity-domains', toValue(slug)] }),
  })
}

export function useRemoveDomain(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `identity/domains/${id}`), { method: 'DELETE' }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['identity-domains', toValue(slug)] }),
  })
}

/** Admin-on-someone-else's-row. Writes the returned row straight into the
 *  cache rather than invalidating, the same reasoning `useUpdateDataPolicy`
 *  gives: the response is the row as it now stands. */
export function useSetDeveloperReporting(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ developerId, ...body }: ReportingPatch & { developerId: number }) =>
      api.patch<ReportingStatus>(
        orgPath(toValue(slug), `settings/developers/${developerId}/reporting`),
        body,
      ),
    onSuccess: () => client.invalidateQueries({ queryKey: ['developers'] }),
  })
}

/** The caller's own objection, either direction -- withdrawing one is the
 *  same person's right as making one. */
export function useSetMyReporting(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: ReportingPatch) =>
      api.patch<ReportingStatus>(orgPath(toValue(slug), 'settings/me/reporting'), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['developers'] }),
  })
}

// -- code host installations ---------------------------------------------------

export function useInstallations(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['installations', toValue(slug)]),
    queryFn: () =>
      api.get<InstallationListResponse>(orgPath(toValue(slug), 'settings/installations')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useCreateInstallation(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: InstallationCreateRequest) =>
      api.post<InstallationCreated>(orgPath(toValue(slug), 'settings/installations'), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['installations', toValue(slug)] }),
  })
}

export function useDeleteInstallation(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `settings/installations/${id}`), {
        method: 'DELETE',
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['installations', toValue(slug)] }),
  })
}

/** Never invalidates `installations` -- the secret is not part of the list
 *  row, so a rotation changes nothing a refetch of that query would show. */
export function useRotateWebhookSecret(slug: MaybeRefOrGetter<string>) {
  return useMutation({
    mutationFn: (id: number) =>
      api.post<WebhookSecret>(
        orgPath(toValue(slug), `settings/installations/${id}/rotate-secret`),
      ),
  })
}

export function useInstallationRepositories(
  slug: MaybeRefOrGetter<string>,
  installationId: MaybeRefOrGetter<number | null>,
) {
  return useQuery({
    queryKey: computed(() => [
      'installation-repositories',
      toValue(slug),
      toValue(installationId),
    ]),
    queryFn: () =>
      api.get<InstallationRepositoriesResponse>(
        orgPath(toValue(slug), `settings/installations/${toValue(installationId)}/repositories`),
      ),
    enabled: computed(() => Boolean(toValue(slug)) && toValue(installationId) !== null),
  })
}

export function useProviderDescriptors(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['installation-providers', toValue(slug)]),
    queryFn: () =>
      api.get<ProviderDescriptorListResponse>(
        orgPath(toValue(slug), 'settings/installations/providers'),
      ),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

/** `GET settings/installations/{provider}/start`. Never cached: opening the
 *  same provider's connect flow twice must mint a fresh, unexpired `state`
 *  each time, not replay a stale one from the query cache. */
export function useInstallStart(slug: MaybeRefOrGetter<string>) {
  return useMutation({
    mutationFn: (provider: Extract<VcsProvider, 'github' | 'gitlab'>) =>
      api.get<InstallStartResponse>(
        orgPath(toValue(slug), `settings/installations/${provider}/start`),
      ),
  })
}

// -- notifications (backend/notifications) ---------------------------------------

export function useNotificationTargets(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['notification-targets', toValue(slug)]),
    queryFn: () =>
      api.get<NotificationTargetListResponse>(
        orgPath(toValue(slug), 'settings/notifications/targets'),
      ),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useCreateNotificationTarget(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: CreateNotificationTargetRequest) =>
      api.post<NotificationTarget>(
        orgPath(toValue(slug), 'settings/notifications/targets'),
        body,
      ),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: ['notification-targets', toValue(slug)] }),
  })
}

export function useDeleteNotificationTarget(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `settings/notifications/targets/${id}`), {
        method: 'DELETE',
      }),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: ['notification-targets', toValue(slug)] }),
  })
}

export function useBudgetRules(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['budget-rules', toValue(slug)]),
    queryFn: () =>
      api.get<BudgetRuleListResponse>(orgPath(toValue(slug), 'settings/notifications/budgets')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useCreateBudgetRule(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: CreateBudgetRuleRequest) =>
      api.post<BudgetRule>(orgPath(toValue(slug), 'settings/notifications/budgets'), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['budget-rules', toValue(slug)] }),
  })
}

export function useUpdateBudgetRule(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: BudgetRulePatch & { id: number }) =>
      api.patch<BudgetRule>(orgPath(toValue(slug), `settings/notifications/budgets/${id}`), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['budget-rules', toValue(slug)] }),
  })
}

export function useDeleteBudgetRule(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `settings/notifications/budgets/${id}`), {
        method: 'DELETE',
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['budget-rules', toValue(slug)] }),
  })
}

export function useTestBudgetRule(slug: MaybeRefOrGetter<string>) {
  return useMutation({
    mutationFn: (id: number) =>
      api.post<BudgetRuleTestResponse>(
        orgPath(toValue(slug), `settings/notifications/budgets/${id}/test`),
        {},
      ),
  })
}

export function useNotificationLog(
  slug: MaybeRefOrGetter<string>,
  before: MaybeRefOrGetter<number | null> = null,
) {
  return useQuery({
    queryKey: computed(() => ['notification-log', toValue(slug), toValue(before) ?? '']),
    queryFn: () => {
      const query = buildQuery({ before: toValue(before), limit: 50 })
      return api.get<NotificationLogPage>(
        orgPath(toValue(slug), `settings/notifications/log${query}`),
      )
    },
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

// -- billing (backend/billing) ------------------------------------------------

export function useBilling(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['billing', toValue(slug)]),
    queryFn: () => api.get<BillingResponse>(orgPath(toValue(slug), 'billing')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

// -- account security (backend/accounts) --------------------------------------
// Not tenant-scoped -- an account's MFA enrolment and sessions span every
// organisation it belongs to, so these hit /auth/ directly rather than
// orgPath().

export function useMfaStatus() {
  return useQuery({
    queryKey: ['mfa-status'],
    queryFn: () => api.get<MfaStatus>('/auth/mfa'),
  })
}

export function useActivateTotp() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (code?: string) =>
      api.post<TotpProvisioning>('/auth/mfa/totp/activate', code ? { code } : {}),
    onSuccess: (result) => {
      if (result.enabled) client.invalidateQueries({ queryKey: ['mfa-status'] })
    },
  })
}

export function useDeactivateTotp() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: () => api.post<TotpProvisioning>('/auth/mfa/totp/deactivate', {}),
    onSuccess: () => client.invalidateQueries({ queryKey: ['mfa-status'] }),
  })
}

export function useChangePassword() {
  return useMutation({
    mutationFn: (body: ChangePasswordRequest) => api.post<void>('/auth/password/change', body),
  })
}

export function useSessions() {
  return useQuery({
    queryKey: ['sessions'],
    queryFn: () => api.get<UserSessionListResponse>('/auth/sessions'),
  })
}

export function useRevokeSession() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) => request<void>(`/auth/sessions/${id}`, { method: 'DELETE' }),
    onSuccess: () => client.invalidateQueries({ queryKey: ['sessions'] }),
  })
}

// -- recommendations (backend/recommendations) ---------------------------------

export function useRecommendations(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['recommendations', toValue(slug)]),
    queryFn: () => api.get<RecommendationListResponse>(orgPath(toValue(slug), 'recommendations')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useUpdateRecommendationStatus(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: RecommendationStatusPatch & { id: number }) =>
      api.post<{ status: string }>(orgPath(toValue(slug), `recommendations/${id}/status`), body),
    onSuccess: () => client.invalidateQueries({ queryKey: ['recommendations', toValue(slug)] }),
  })
}

export function useTestRecommendation(slug: MaybeRefOrGetter<string>) {
  return useMutation({
    mutationFn: ({ id, ...body }: RecommendationTestRequest & { id: number }) =>
      api.post<RecommendationTestResponse>(
        orgPath(toValue(slug), `recommendations/${id}/test`),
        body,
      ),
  })
}

// -- vendor plans (backend/pricing) --------------------------------------------

export function useVendorPlans(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['vendor-plans', toValue(slug)]),
    queryFn: () =>
      api.get<VendorPlanListResponse>(orgPath(toValue(slug), 'settings/vendor-plans')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

export function useCreateVendorPlan(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: CreateVendorPlanRequest) =>
      api.post<VendorPlan>(orgPath(toValue(slug), 'settings/vendor-plans'), body),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['vendor-plans', toValue(slug)] })
      client.invalidateQueries({ queryKey: ['vendor-plans-usage', toValue(slug)] })
    },
  })
}

export function useUpdateVendorPlan(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ id, ...body }: VendorPlanPatch & { id: number }) =>
      api.patch<VendorPlan>(orgPath(toValue(slug), `settings/vendor-plans/${id}`), body),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['vendor-plans', toValue(slug)] })
      client.invalidateQueries({ queryKey: ['vendor-plans-usage', toValue(slug)] })
    },
  })
}

export function useDeleteVendorPlan(slug: MaybeRefOrGetter<string>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: number) =>
      request<void>(orgPath(toValue(slug), `settings/vendor-plans/${id}`), { method: 'DELETE' }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['vendor-plans', toValue(slug)] })
      client.invalidateQueries({ queryKey: ['vendor-plans-usage', toValue(slug)] })
    },
  })
}

/** Any member, not admin-gated -- matches `pricing.views.VendorPlanUsageView`. */
export function useVendorPlanUsage(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['vendor-plans-usage', toValue(slug)]),
    queryFn: () =>
      api.get<VendorPlanUsageResponse>(orgPath(toValue(slug), 'settings/vendor-plans/usage')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}

// -- quota ---------------------------------------------------------------------

/** No date window: `quota_snapshot` carries only the latest reading per
 *  (provider, window_kind) -- `backend/quota/queries.py`'s `latest_snapshots`
 *  takes no range either. Any member, same reasoning as `PolicyView`'s GET. */
export function useQuota(slug: MaybeRefOrGetter<string>) {
  return useQuery({
    queryKey: computed(() => ['quota', toValue(slug)]),
    queryFn: () => api.get<QuotaResponse>(orgPath(toValue(slug), 'quota')),
    enabled: computed(() => Boolean(toValue(slug))),
  })
}
