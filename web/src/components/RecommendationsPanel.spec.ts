import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type {
  NotificationTarget,
  NotificationTargetListResponse,
  Recommendation,
  RecommendationListResponse,
} from '@/api/types'

function target(overrides: Partial<NotificationTarget> = {}): NotificationTarget {
  return {
    id: 9,
    kind: 'email',
    address: 'oncall@acme.example',
    has_secret: false,
    created_at: '2026-06-01T00:00:00Z',
    revoked_at: null,
    ...overrides,
  }
}

function recommendation(overrides: Partial<Recommendation> = {}): Recommendation {
  return {
    id: 1,
    kind: 'cache_bloat',
    subject_kind: 'team',
    subject_key: 'platform',
    window_start: '2026-06-01',
    window_end: '2026-06-30',
    basis: 'estimated',
    estimated_savings: {
      value: 187_500,
      unit: 'usd_micros',
      attribution: {},
      estimated: true,
      suppressed: false,
    },
    evidence: {},
    status: 'open',
    verdict: 'pending',
    realized_savings: null,
    measured_at: null,
    created_at: '2026-06-20T10:00:00Z',
    ...overrides,
  }
}

const data = ref<RecommendationListResponse | undefined>(undefined)
const status = ref<'pending' | 'error' | 'success'>('success')
const role = ref<'owner' | 'admin' | 'member'>('owner')
const targetsData = ref<NotificationTargetListResponse | undefined>({ targets: [target()] })

const updateStatusMutate = vi.fn()
const testRecommendationMutate = vi.fn()

vi.mock('@/api/queries', () => ({
  useRecommendations: () => ({ data, status, error: ref(null) }),
  useUpdateRecommendationStatus: () => ({
    mutate: updateStatusMutate,
    isPending: ref(false),
  }),
  useNotificationTargets: () => ({ data: targetsData, status: ref('success'), error: ref(null) }),
  useTestRecommendation: () => ({
    mutate: testRecommendationMutate,
    isPending: ref(false),
  }),
}))

vi.mock('@/stores/session', () => ({
  useSessionStore: () => ({ role: role.value }),
}))

import RecommendationsPanel from './RecommendationsPanel.vue'

function render(props: { slug?: string; limit?: number } = {}) {
  return mount(RecommendationsPanel, { props: { slug: 'acme', ...props } })
}

describe('RecommendationsPanel', () => {
  it('renders the measured/estimated summary header', () => {
    data.value = {
      summary: { measured: 2, estimated: 3 },
      recommendations: [recommendation()],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('2 measured')
    expect(wrapper.text()).toContain('3 estimated')
  })

  it('renders an empty state with no recommendations', () => {
    data.value = { summary: { measured: 0, estimated: 0 }, recommendations: [] }

    const wrapper = render()

    expect(wrapper.text()).toContain('No recommendations yet')
  })

  it('renders a finding with its subject, basis chip and savings', () => {
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation()],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('Cache bloat')
    expect(wrapper.text()).toContain('team: platform')
    expect(wrapper.text()).toContain('estimated')
    expect(wrapper.text()).toContain('$0.19') // 187_500 micros, compact
  })

  it('shows a realized savings figure alongside the estimate once measured', () => {
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [
        recommendation({
          verdict: 'realized',
          measured_at: '2026-07-05T10:00:00Z',
          realized_savings: {
            value: 180_000,
            unit: 'usd_micros',
            attribution: {},
            estimated: true,
            suppressed: false,
          },
        }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('Realized')
    expect(wrapper.text()).toContain('realized:')
  })

  it('limits the rows shown without changing the summary counts', () => {
    data.value = {
      summary: { measured: 0, estimated: 5 },
      recommendations: [
        recommendation({ id: 1, subject_key: 'a' }),
        recommendation({ id: 2, subject_key: 'b' }),
        recommendation({ id: 3, subject_key: 'c' }),
      ],
    }

    const wrapper = render({ limit: 2 })

    expect(wrapper.text()).toContain('5 estimated')
    expect(wrapper.findAll('tbody tr')).toHaveLength(2)
  })

  it('shows acknowledge and dismiss actions for an admin', () => {
    role.value = 'admin'
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation()],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('Acknowledge')
    expect(wrapper.text()).toContain('Dismiss')
  })

  it('hides status actions from a plain member', () => {
    role.value = 'member'
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation()],
    }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('Acknowledge')
    expect(wrapper.text()).not.toContain('Dismiss')
  })

  it('never offers a status action on an informational finding', () => {
    role.value = 'owner'
    data.value = {
      summary: { measured: 1, estimated: 0 },
      recommendations: [recommendation({ status: 'informational', basis: 'measured' })],
    }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('Acknowledge')
    expect(wrapper.text()).not.toContain('Dismiss')
  })

  it('acknowledges a recommendation when the button is clicked', async () => {
    role.value = 'owner'
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation({ id: 42 })],
    }

    const wrapper = render()
    const button = wrapper.findAll('button').find((b) => b.text() === 'Acknowledge')
    await button?.trigger('click')

    expect(updateStatusMutate).toHaveBeenCalledWith({ id: 42, status: 'acknowledged' })
  })

  it('dismisses a recommendation when the button is clicked', async () => {
    role.value = 'owner'
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation({ id: 7 })],
    }

    const wrapper = render()
    const button = wrapper.findAll('button').find((b) => b.text() === 'Dismiss')
    await button?.trigger('click')

    expect(updateStatusMutate).toHaveBeenCalledWith({ id: 7, status: 'dismissed' })
  })

  it('offers reopen instead of dismiss once a recommendation is dismissed', () => {
    role.value = 'owner'
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation({ status: 'dismissed' })],
    }

    const wrapper = render()
    const buttons = wrapper.findAll('button').map((b) => b.text())

    expect(buttons).toContain('Reopen')
    expect(buttons).not.toContain('Dismiss')
  })

  it('shows an admin a target select and a send-test button', () => {
    role.value = 'admin'
    targetsData.value = { targets: [target()] }
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation()],
    }

    const wrapper = render()

    expect(wrapper.find('select.test-select').exists()).toBe(true)
    expect(wrapper.text()).toContain('Send test')
  })

  it('hides the send-test affordance from a plain member', () => {
    role.value = 'member'
    targetsData.value = { targets: [target()] }
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation()],
    }

    const wrapper = render()

    expect(wrapper.find('select.test-select').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Send test')
  })

  it('fires the test mutation with the chosen target once sent', async () => {
    role.value = 'admin'
    targetsData.value = { targets: [target({ id: 5 })] }
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation({ id: 13 })],
    }

    const wrapper = render()
    await wrapper.find('select.test-select').setValue('5')
    const button = wrapper.findAll('button').find((b) => b.text() === 'Send test')
    await button?.trigger('click')

    expect(testRecommendationMutate).toHaveBeenCalledWith(
      { id: 13, target: 5 },
      expect.anything(),
    )
  })

  it('never renders a developer-grain subject', () => {
    data.value = {
      summary: { measured: 0, estimated: 1 },
      recommendations: [recommendation({ subject_kind: 'seat', subject_key: '' })],
    }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('developer')
  })
})
