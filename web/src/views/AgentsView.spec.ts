/* The view layer only: that every row renders with no suppression branch
 * (unlike DevelopersView, this screen has none -- docs/subject-model.md),
 * and that the environment/team filters are passed through to useAgents. */
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { AgentListResponse } from '@/api/types'

const agentsData = ref<AgentListResponse | null>(null)
const useAgents = vi.fn(() => ({
  data: agentsData,
  status: ref('success'),
  error: ref(null),
}))

vi.mock('@/api/queries', () => ({
  useAgents: (...args: unknown[]) =>
    (useAgents as unknown as (...a: unknown[]) => unknown)(...args),
}))
vi.mock('@/lib/useTenant', () => ({
  useTenant: () => ({ slug: ref('acme'), name: ref('Acme') }),
}))
// The date range lives in the router this spec does not mount; a flat mock
// keeps the mount hermetic, the same reasoning SettingsView.spec.ts gives.
vi.mock('@/lib/urlState', async () => {
  const actual = await vi.importActual<typeof import('@/lib/urlState')>('@/lib/urlState')
  return {
    ...actual,
    useDateRange: () => ({ start: ref('2026-01-01'), end: ref('2026-02-01') }),
    useSort: () => ({ key: ref('cost'), direction: ref('desc'), toggle: vi.fn() }),
  }
})

import AgentsView from './AgentsView.vue'

const ROW = {
  agent_service: 'invoice-extractor',
  agent_environment: 'prod',
  owning_team: 'platform',
  model: 'claude-sonnet-4-5',
  requests: 42,
  cost: {
    value: 5_000_000,
    unit: 'usd_micros',
    attribution: {},
    estimated: true,
    suppressed: false,
  },
  vendor_cost: {
    value: 4_800_000,
    unit: 'usd_micros',
    attribution: {},
    estimated: false,
    suppressed: false,
  },
  input_tokens: {
    value: 1000,
    unit: 'tokens',
    attribution: {},
    estimated: false,
    suppressed: false,
  },
  output_tokens: {
    value: 200,
    unit: 'tokens',
    attribution: {},
    estimated: false,
    suppressed: false,
  },
  customers: 3,
}

const render = () => mount(AgentsView, { global: { stubs: { PageHeader: true } } })

describe('AgentsView', () => {
  beforeEach(() => {
    useAgents.mockClear()
    agentsData.value = { results: [ROW] }
  })

  it('renders an agent row with no suppression state', () => {
    const wrapper = render()

    expect(wrapper.text()).toContain('invoice-extractor')
    expect(wrapper.text()).toContain('prod')
    expect(wrapper.text()).toContain('platform')
    // No "excluded"/"withheld" affordance anywhere on this screen.
    expect(wrapper.text()).not.toContain('Exclude')
  })

  it('shows the empty state when there is no agent spend in range', () => {
    agentsData.value = { results: [] }
    const wrapper = render()

    expect(wrapper.text()).toContain('No agent spend in this range')
  })

  it('passes the environment and team filters through to useAgents', async () => {
    const wrapper = render()
    agentsData.value = { results: [ROW] } // populate the <select> options

    const selects = wrapper.findAll('select')
    await selects[0]!.setValue('prod')
    await selects[1]!.setValue('platform')

    // useAgents is called once, at mount, with a computed ref for each
    // filter -- MaybeRefOrGetter, resolved with `toValue` by the query layer.
    // Read `.value` here the same way.
    const [, environmentArg, teamArg] = useAgents.mock.calls[0]! as unknown as [
      unknown,
      { value: string | null },
      { value: string | null },
    ]
    expect(environmentArg.value).toBe('prod')
    expect(teamArg.value).toBe('platform')
  })
})
