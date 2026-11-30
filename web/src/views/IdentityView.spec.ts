/* The mutations are mocked, not the endpoints -- this is about the view's
 * wiring: that a queue row renders with its proposal, that Confirm calls the
 * confirm mutation for that row, and that a 409 (plan 010's conflict) renders
 * as the honest version of what the backend actually returns (an id, not a
 * name or method). Pattern: `ConnectorsView.spec.ts`. */
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import { ApiError } from '@/api/client'
import type {
  ConfirmResponse,
  DomainListResponse,
  Role,
  UnresolvedIdentity,
  UnresolvedListResponse,
} from '@/api/types'

const unresolvedData = ref<UnresolvedListResponse | undefined>(undefined)
const domainsData = ref<DomainListResponse | undefined>({ results: [] })
const confirmMutate = vi.fn()
const unlinkMutate = vi.fn()
const addDomainMutate = vi.fn()
const removeDomainMutate = vi.fn()
const role = ref<Role | null>('admin')

vi.mock('@/api/queries', () => ({
  useUnresolved: () => ({ data: unresolvedData, status: ref('success'), error: ref(null) }),
  useConfirmIdentity: () => ({ mutate: confirmMutate }),
  useUnlinkAccount: () => ({ mutate: unlinkMutate }),
  useDomains: () => ({ data: domainsData, status: ref('success'), error: ref(null) }),
  useAddDomain: () => ({ mutate: addDomainMutate }),
  useRemoveDomain: () => ({ mutate: removeDomainMutate }),
}))
vi.mock('@/lib/useTenant', () => ({
  useTenant: () => ({
    slug: ref('acme'),
    name: ref('Acme'),
    session: {
      get role() {
        return role.value
      },
    },
  }),
}))

import IdentityView from './IdentityView.vue'

const render = () => mount(IdentityView, { global: { stubs: { PageHeader: true } } })

function unresolvedRow(overrides: Partial<UnresolvedIdentity> = {}): UnresolvedIdentity {
  return {
    account_id: 7,
    kind: 'git_email',
    value: 'ada@example.com',
    source: 'commit',
    full_name: 'Ada Lovelace',
    first_seen_at: '2026-08-01T10:00:00Z',
    last_seen_at: '2026-08-20T10:00:00Z',
    attempts: 3,
    evidence: { commits: 5 },
    proposal: {
      user: { id: 1, name: 'Ada Lovelace', primary_email: 'ada@example.com' },
      method: 'exact_email',
      confidence: 0.87,
    },
    ...overrides,
  }
}

describe('IdentityView', () => {
  beforeEach(() => {
    confirmMutate.mockReset()
    unlinkMutate.mockReset()
    addDomainMutate.mockReset()
    removeDomainMutate.mockReset()
    role.value = 'admin'
    unresolvedData.value = { results: [unresolvedRow()], page_size: 200, total: 1 }
    domainsData.value = { results: [] }
  })

  it('renders a queue row with its proposal', () => {
    const wrapper = render()

    expect(wrapper.text()).toContain('git_email: ada@example.com')
    expect(wrapper.text()).toContain('Ada Lovelace')
    expect(wrapper.text()).toContain('exact_email')
    // Unrounded -- the ladder's own figure, not a word chosen for it.
    expect(wrapper.text()).toContain('0.87')
    expect(wrapper.text()).toContain('Showing 1 of 1')
  })

  it('confirming the proposal calls the confirm mutation for that account', async () => {
    const wrapper = render()

    const confirmButton = wrapper
      .findAll('button')
      .find((btn) => btn.text() === 'Confirm proposal')
    if (!confirmButton) throw new Error('no "Confirm proposal" button found')
    await confirmButton.trigger('click')

    expect(confirmMutate).toHaveBeenCalledTimes(1)
    const [payload] = confirmMutate.mock.calls[0]!
    expect(payload).toEqual({ accountId: 7 })
  })

  it('shows an unlink action once a confirm succeeds', async () => {
    confirmMutate.mockImplementation(
      (_vars: unknown, handlers: { onSuccess?: (r: ConfirmResponse) => void }) => {
        handlers.onSuccess?.({
          account_id: 7,
          user: { id: 1, name: 'Ada Lovelace', primary_email: 'ada@example.com' },
          method: 'manual',
          confirmed: true,
        })
      },
    )
    const wrapper = render()

    const confirmButton = wrapper
      .findAll('button')
      .find((btn) => btn.text() === 'Confirm proposal')
    if (!confirmButton) throw new Error('no "Confirm proposal" button found')
    await confirmButton.trigger('click')

    expect(wrapper.text()).toContain('Linked to Ada Lovelace')
    expect(wrapper.findAll('button').some((btn) => btn.text() === 'Unlink')).toBe(true)
  })

  it('renders a 409 conflict honestly -- an id, not an invented name or method', async () => {
    confirmMutate.mockImplementation(
      (_vars: unknown, handlers: { onError?: (e: unknown) => void }) => {
        handlers.onError?.(
          new ApiError(
            409,
            { detail: 'This account is already linked to another person.', kept_user_id: 42 },
            '/api/v1/orgs/acme/identity/unresolved/7/confirm',
          ),
        )
      },
    )
    const wrapper = render()

    const confirmButton = wrapper
      .findAll('button')
      .find((btn) => btn.text() === 'Confirm proposal')
    if (!confirmButton) throw new Error('no "Confirm proposal" button found')
    await confirmButton.trigger('click')

    expect(wrapper.text()).toContain('Already linked to another person (id 42); unlink first.')
  })

  it('hides the queue and shows "Admins only" for a role below IsTenantAdmin', () => {
    role.value = 'team_lead'
    const wrapper = render()

    expect(wrapper.text()).toContain('Admins only')
    expect(wrapper.find('table').exists()).toBe(false)
  })
})
