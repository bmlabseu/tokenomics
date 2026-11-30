/* The page, mounted per role.
 *
 * Stands in for the visual check: `vue-tsc` catches a mistyped binding, but
 * not a switch that renders movable for someone the backend will refuse. That
 * mistake is invisible until a member clicks it and gets a 403, so it is worth
 * a test rather than a look. */
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type {
  AttributionRuleSetResponse,
  DataPolicy,
  InvitationListResponse,
  IssuedReadApiKey,
  MemberListResponse,
  PeriodListResponse,
  ReadApiKeyListResponse,
  Role,
  TeamOptionListResponse,
} from '@/api/types'

const policy = ref<DataPolicy>({
  reporting_granularity: 'team_only',
  min_group_size: 5,
  raw_event_retention_days: 90,
  rollup_retention_days: 1095,
  collect_file_paths: true,
  hash_file_paths: false,
  collect_tool_details: false,
  collect_prompts: false,
  collect_line_attribution: false,
  collect_local_repos: true,
  collect_unknown_repos: true,
  repo_allow: [],
  lawful_basis_note: '',
  works_council_approved_at: null,
  repo_filter_enforcing: true,
  repo_owners: ['github.com/acme'],
})
const role = ref<Role | null>('owner')
const mutate = vi.fn()

// -- members, invitations, read API keys --------------------------------------
// A viewer's own membership id is 1 (owner@acme.example) unless a test moves
// it, so `isSelf` has something concrete to compare against.

const members = ref<MemberListResponse>({
  members: [
    {
      id: 1,
      user: { id: 100, email: 'owner@acme.example', display_name: 'Owner' },
      role: 'owner',
      team: null,
      source: 'signup',
      created_at: '2026-01-01T00:00:00Z',
    },
    {
      id: 2,
      user: { id: 200, email: 'member@acme.example', display_name: 'Member' },
      role: 'member',
      team: null,
      source: 'invite',
      created_at: '2026-01-02T00:00:00Z',
    },
  ],
})
const invitations = ref<InvitationListResponse>({ invitations: [] })
const apiKeys = ref<ReadApiKeyListResponse>({ keys: [] })
const teamOptions = ref<TeamOptionListResponse>({ teams: [] })
const currentUserId = ref(100)
const hasApiKeysFeature = ref(true)

const updateMemberMutate = vi.fn()
const removeMemberMutate = vi.fn()
const inviteMemberMutate = vi.fn()
const revokeInvitationMutate = vi.fn()
const createApiKeyMutate = vi.fn(
  (_body: unknown, handlers?: { onSuccess?: (data: IssuedReadApiKey) => void }) => {
    handlers?.onSuccess?.({
      key: {
        id: 9,
        label: 'Metabase',
        prefix: 'al_read_abc123',
        created_by: 'owner@acme.example',
        created_at: '2026-01-01T00:00:00Z',
        last_used_at: null,
        expires_at: null,
        revoked_at: null,
      },
      raw: 'al_read_the-one-and-only-copy',
    })
  },
)
const revokeApiKeyMutate = vi.fn()

// -- monthly close --------------------------------------------------------------

const periods = ref<PeriodListResponse>({
  periods: [
    {
      period: '2026-06',
      closed_at: '2026-07-05T04:15:00Z',
      closed_by: 'owner@acme.example',
      ruleset_version: 1,
      row_count: 42,
      cost_usd_derived_micros: {
        value: 1_250_000,
        unit: 'usd_micros',
        attribution: {},
        estimated: false,
        suppressed: false,
      },
      ledger_total_micros: {
        value: 1_250_000,
        unit: 'usd_micros',
        attribution: {},
        estimated: false,
        suppressed: false,
      },
      restatements: 0,
    },
  ],
  next_closable: {
    period: '2026-07',
    check: {
      open_intervals: 0,
      late_sessions: 0,
      already_closed: false,
      ledger_preview_micros: 500_000,
    },
  },
})
const rules = ref<AttributionRuleSetResponse>({
  version: 1,
  effective_from: '2026-01-01T00:00:00Z',
  note: 'commit and branch',
  rules: [{ position: 0, method: 'commit_sha', grade: 'exact', confidence: 1 }],
})
const closePeriodMutate = vi.fn()

vi.mock('@/api/queries', () => ({
  useDataPolicy: () => ({ data: policy, status: ref('success'), error: ref(null) }),
  useUpdateDataPolicy: () => ({ mutate, error: ref(null) }),
  // Reconciliation is not wired up yet; return an empty success so the panel is
  // inert and the policy assertions below are what the test actually checks.
  useReconciliation: () => ({ data: ref(null), status: ref('success'), error: ref(null) }),
  useMembers: () => ({ data: members, status: ref('success'), error: ref(null) }),
  useUpdateMember: () => ({ mutate: updateMemberMutate, isPending: ref(false) }),
  useRemoveMember: () => ({ mutate: removeMemberMutate, isPending: ref(false) }),
  useInvitations: () => ({ data: invitations, status: ref('success'), error: ref(null) }),
  useInviteMember: () => ({ mutate: inviteMemberMutate, isPending: ref(false) }),
  useRevokeInvitation: () => ({ mutate: revokeInvitationMutate, isPending: ref(false) }),
  useApiKeys: () => ({ data: apiKeys, status: ref('success'), error: ref(null) }),
  useCreateApiKey: () => ({ mutate: createApiKeyMutate, isPending: ref(false) }),
  useRevokeApiKey: () => ({ mutate: revokeApiKeyMutate, isPending: ref(false) }),
  useTeamOptions: () => ({ data: teamOptions, status: ref('success'), error: ref(null) }),
  usePeriods: () => ({ data: periods, status: ref('success'), error: ref(null) }),
  useClosePeriod: () => ({ mutate: closePeriodMutate, isPending: ref(false) }),
  useAttributionRules: () => ({ data: rules, status: ref('success'), error: ref(null) }),
}))
vi.mock('@/lib/useTenant', () => ({
  useTenant: () => ({
    slug: ref('acme'),
    name: ref('Acme'),
    session: {
      get role() {
        return role.value
      },
      get me() {
        return { user: { id: currentUserId.value, email: 'me@acme.example', display_name: 'Me' } }
      },
      hasFeature: (name: string) => name === 'organizations:api-keys' && hasApiKeysFeature.value,
    },
  }),
}))
// FeatureGate reads the store directly (not through useTenant), so it needs
// its own mock -- kept in lockstep with the one above for the one flag this
// spec actually flips (`hasApiKeysFeature`).
vi.mock('@/stores/session', () => ({
  useSessionStore: () => ({
    hasFeature: (name: string) => name === 'organizations:api-keys' && hasApiKeysFeature.value,
    me: { plugin_features: [] },
  }),
}))
// The reconciliation panel reads the date range, which lives in the router this
// spec does not mount; a flat mock keeps the mount hermetic.
vi.mock('@/lib/urlState', () => ({
  useDateRange: () => ({ start: ref('2026-01-01'), end: ref('2026-02-01') }),
  // The `?connected=` banner reads this directly; a plain ref stands in for
  // the router-backed query param without mounting a router, the same
  // reasoning `OnboardingView.spec.ts` gives for `agentKey`.
  useQueryParam: () => ref(''),
}))

import SettingsView from './SettingsView.vue'

const render = () =>
  mount(SettingsView, {
    // AuditLog, InstallationsPanel, NotificationsPanel and VendorPlansPanel
    // each run their own query and read the session store directly; this
    // spec is about the data-policy panels above them, so all of them are
    // stubbed the same way PageHeader and DateRangeControl already are.
    global: {
      stubs: {
        PageHeader: true,
        DateRangeControl: true,
        AuditLog: true,
        InstallationsPanel: true,
        NotificationsPanel: true,
        BillingPanel: true,
        SecurityPanel: true,
        VendorPlansPanel: true,
      },
    },
  })

/** The repository-scope switches, in the order the page lays them out. */
const switches = (wrapper: ReturnType<typeof render>) => wrapper.findAll('.switch-row input')

/** One of them, and a clear failure rather than `undefined` if it is missing. */
function box(wrapper: ReturnType<typeof render>, index: number) {
  const found = switches(wrapper)[index]
  if (!found) throw new Error(`no repository-scope switch at index ${index}`)
  return found
}

describe('SettingsView', () => {
  beforeEach(() => {
    mutate.mockClear()
    updateMemberMutate.mockClear()
    removeMemberMutate.mockClear()
    inviteMemberMutate.mockClear()
    revokeInvitationMutate.mockClear()
    createApiKeyMutate.mockClear()
    revokeApiKeyMutate.mockClear()
    closePeriodMutate.mockClear()
    policy.value = { ...policy.value, collect_local_repos: true, collect_unknown_repos: true }
    invitations.value = { invitations: [] }
    apiKeys.value = { keys: [] }
    teamOptions.value = { teams: [] }
    currentUserId.value = 100
    hasApiKeysFeature.value = true
  })

  it('lets an owner move both switches', () => {
    role.value = 'owner'
    const boxes = switches(render())

    expect(boxes).toHaveLength(2)
    expect(boxes.every((box) => box.attributes('disabled') === undefined)).toBe(true)
  })

  it('sends only the field that moved', () => {
    // The endpoint leaves a field it was not sent exactly as it was, so a
    // whole-object PATCH would silently re-assert every other setting from a
    // page that may have been open since before someone else changed one.
    role.value = 'owner'
    box(render(), 0).setValue(false)

    expect(mutate).toHaveBeenCalledTimes(1)
    expect(mutate).toHaveBeenCalledWith({ collect_unknown_repos: false }, expect.anything())
  })

  it('lets an admin switch collection off but not back on', () => {
    role.value = 'admin'
    policy.value = { ...policy.value, collect_local_repos: false }
    const wrapper = render()

    expect(box(wrapper, 0).attributes('disabled')).toBeUndefined()
    expect(box(wrapper, 1).attributes('disabled')).toBeDefined()
  })

  it('shows a member the policy, read-only, with the reason', () => {
    role.value = 'member'
    const wrapper = render()

    expect(switches(wrapper).every((box) => box.attributes('disabled') !== undefined)).toBe(true)
    expect(wrapper.text()).toContain('owner or admin')
    // Reading it is the point: someone whose numbers are suppressed should not
    // have to ask an admin what the rule is.
    expect(wrapper.text()).toContain('github.com/acme')
  })

  it('reserves the allow list for the owner', () => {
    role.value = 'admin'
    const wrapper = render()

    expect(wrapper.find('#repo-allow').attributes('disabled')).toBeDefined()
  })

  it('says so when the filter cannot yet decide anything', () => {
    role.value = 'owner'
    policy.value = { ...policy.value, repo_filter_enforcing: false, repo_owners: [] }
    const wrapper = render()

    expect(wrapper.find('.notice').exists()).toBe(true)
    expect(wrapper.text()).toContain('Connect a VCS app')
  })

  it('states that refused spend still counts, so the totals are not read as shrinking', () => {
    role.value = 'owner'
    expect(render().text()).toContain('unattributed')
  })

  describe('members', () => {
    it('renders every member', () => {
      role.value = 'owner'
      const wrapper = render()

      expect(wrapper.text()).toContain('owner@acme.example')
      expect(wrapper.text()).toContain('member@acme.example')
    })

    it('disables the role select for a plain member', () => {
      role.value = 'member'
      currentUserId.value = 200 // the member row itself, so isSelf is also false for row 1
      const wrapper = render()

      const roleSelects = wrapper.findAll('.role-select')
      expect(roleSelects.length).toBeGreaterThan(0)
      expect(roleSelects.every((select) => select.attributes('disabled') !== undefined)).toBe(
        true,
      )
    })

    it('lets an owner touch a member row but not their own', () => {
      role.value = 'owner'
      currentUserId.value = 100 // owner@acme.example, membership id 1
      const wrapper = render()

      const roleSelects = wrapper.findAll('.role-select')
      // Row order follows `members.members` -- id 1 is the viewer's own row.
      expect(roleSelects[0]?.attributes('disabled')).toBeDefined()
      expect(roleSelects[1]?.attributes('disabled')).toBeUndefined()
    })
  })

  describe('read API keys', () => {
    it('shows the raw key once, right after issuing it', async () => {
      role.value = 'owner'
      const wrapper = render()

      // The Invitations panel's form renders first in document order -- the
      // key-issue form is the second `<form>` on the page.
      await wrapper.find('#key-label').setValue('Metabase')
      const forms = wrapper.findAll('form')
      const keyForm = forms[forms.length - 1]
      if (!keyForm) throw new Error('the API key form did not render')
      await keyForm.trigger('submit')

      expect(createApiKeyMutate).toHaveBeenCalled()
      expect(wrapper.text()).toContain('al_read_the-one-and-only-copy')
      expect(wrapper.text()).toContain('shown once')
    })

    it('is not rendered when the feature flag is off', () => {
      role.value = 'owner'
      hasApiKeysFeature.value = false
      const wrapper = render()

      expect(wrapper.text()).not.toContain('API keys')
    })
  })

  describe('monthly close', () => {
    /** The mocked panel has exactly one such button, and only for an owner. */
    const closeButton = (wrapper: ReturnType<typeof render>) =>
      wrapper.findAll('button').find((button) => button.text() === 'Close')

    it('renders the close history and the next-closable preview', () => {
      role.value = 'owner'
      const wrapper = render()

      expect(wrapper.text()).toContain('2026-06')
      expect(wrapper.text()).toContain('owner@acme.example')
      expect(wrapper.text()).toContain('2026-07')
      expect(closeButton(wrapper)).toBeDefined()
    })

    it('hides the close action from anyone but an owner', () => {
      role.value = 'admin'
      const wrapper = render()

      // The history itself is not owner-gated -- only closing a period is.
      expect(wrapper.text()).toContain('2026-06')
      expect(closeButton(wrapper)).toBeUndefined()
    })
  })
})
