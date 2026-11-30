import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { Metric, SessionListResponse, SessionRow } from '@/api/types'

function metric(value: number | null, overrides: Partial<Metric> = {}): Metric {
  return {
    value,
    unit: 'count',
    attribution: {},
    estimated: false,
    suppressed: false,
    ...overrides,
  }
}

function row(overrides: Partial<SessionRow> = {}): SessionRow {
  return {
    session_id: 'sess-1',
    tool: 'claude_code',
    developer_id: 'dev-1',
    started_at: '2026-08-20T10:00:00',
    ended_at: '2026-08-20T10:05:00',
    models: ['claude-sonnet-4-5'],
    requests: metric(5, { unit: 'count' }),
    tokens_total: metric(1500, { unit: 'tokens' }),
    cost_usd_derived_micros: metric(1_200_000, { unit: 'usd_micros', estimated: true }),
    ...overrides,
  }
}

const response = ref<SessionListResponse | undefined>(undefined)
const status = ref<'pending' | 'error' | 'success'>('success')
const useSessionList = vi.fn(() => ({ data: response, status, error: ref(null) }))

vi.mock('@/api/queries', () => ({
  useSessionList: (...args: unknown[]) => useSessionList(...(args as [])),
}))

import SessionList from './SessionList.vue'

function render() {
  return mount(SessionList, {
    props: { slug: 'acme', start: '2026-08-01', end: '2026-08-27' },
    global: { stubs: { RouterLink: { template: '<a :href="to"><slot /></a>', props: ['to'] } } },
  })
}

describe('SessionList', () => {
  it('renders one row per session, with the figures formatted', () => {
    response.value = { sessions: [row()], suppressed: false }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('sess-1')
    expect(wrapper.text()).toContain('claude_code')
    expect(wrapper.text()).toContain('5') // requests
    expect(wrapper.text()).toContain('1,500') // tokens
  })

  it('links each row to its session detail page, carrying the org query param', () => {
    response.value = { sessions: [row({ session_id: 'sess-xyz' })], suppressed: false }
    status.value = 'success'

    const wrapper = render()

    const link = wrapper.find('a')
    expect(link.attributes('href')).toBe('/sessions/sess-xyz?org=acme')
  })

  it('renders the ordinary empty state when there are no sessions and nothing is suppressed', () => {
    response.value = { sessions: [], suppressed: false }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('No sessions in this range')
    expect(wrapper.find('table').exists()).toBe(false)
  })

  it('renders the suppressed banner instead of a table when the policy withholds these sessions', () => {
    response.value = { sessions: [], suppressed: true, reason: 'individual_reporting_disabled' }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.find('.well').exists()).toBe(true)
    expect(wrapper.find('table').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('No sessions in this range')
  })

  it('passes prNumber through to useSessionList, the PR routes filter', () => {
    response.value = { sessions: [], suppressed: false }
    status.value = 'success'
    useSessionList.mockClear()

    mount(SessionList, {
      props: { slug: 'acme', start: '2026-08-01', end: '2026-08-27', prNumber: 42 },
      global: {
        stubs: { RouterLink: { template: '<a :href="to"><slot /></a>', props: ['to'] } },
      },
    })

    const [, filter] = useSessionList.mock.calls[0]! as unknown as [
      unknown,
      { prNumber: { value: number } },
    ]
    expect(filter.prNumber.value).toBe(42)
  })
})
