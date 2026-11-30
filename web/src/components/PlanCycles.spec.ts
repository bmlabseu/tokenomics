import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { VendorPlanUsage, VendorPlanUsageResponse } from '@/api/types'

function usage(overrides: Partial<VendorPlanUsage> = {}): VendorPlanUsage {
  return {
    id: 1,
    provider: 'anthropic',
    label: '40x Claude Max',
    seats: 40,
    monthly_price_micros: 90_000_000,
    reset_day: 15,
    created_at: '2026-08-01T10:00:00Z',
    cycle: { start: '2026-08-15', end: '2026-09-15', day: 18, days: 31 },
    plan_cost: {
      value: 3_600_000_000,
      unit: 'usd_micros',
      attribution: {},
      estimated: false,
      suppressed: false,
    },
    cycle_spend: {
      value: 1_200_000_000,
      unit: 'usd_micros',
      attribution: {},
      estimated: true,
      suppressed: false,
    },
    projected: null,
    pace: null,
    ...overrides,
  }
}

const usageData = ref<VendorPlanUsageResponse | undefined>(undefined)
const usageStatus = ref<'pending' | 'error' | 'success'>('success')

vi.mock('@/api/queries', () => ({
  useVendorPlanUsage: () => ({ data: usageData, status: usageStatus, error: ref(null) }),
}))

import PlanCycles from './PlanCycles.vue'

function render() {
  return mount(PlanCycles, { props: { slug: 'acme' } })
}

describe('PlanCycles', () => {
  it('renders the cycle range with the exclusive end shown inclusively', () => {
    usageData.value = { plans: [usage()] }

    const wrapper = render()

    expect(wrapper.text()).toContain('Aug 15')
    expect(wrapper.text()).toContain('Sep 14')
    expect(wrapper.text()).toContain('day 18 of 31')
  })

  it('renders an empty state with no plans configured', () => {
    usageData.value = { plans: [] }

    const wrapper = render()

    expect(wrapper.text()).toContain('No vendor plans configured')
  })

  it('shows "not enough data yet" rather than a fabricated projection', () => {
    usageData.value = { plans: [usage({ projected: null })] }

    const wrapper = render()

    expect(wrapper.text()).toContain('not enough data yet')
  })

  it('renders a projected figure when the API supplies one', () => {
    usageData.value = {
      plans: [
        usage({
          projected: {
            value: 3_800_000_000,
            unit: 'usd_micros',
            attribution: {},
            estimated: true,
            suppressed: false,
          },
        }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('not enough data yet')
  })

  it('shows an amber running-ahead note, never a red pill, once pace is over threshold', () => {
    usageData.value = {
      plans: [
        usage({
          pace: {
            expected_fraction: 0.5,
            delta_fraction: 0.2,
            projected_at_cycle_end_fraction: 1.4,
            exhausts_at: '2026-09-10T00:00:00Z',
          },
        }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('Running ahead of pace')
    expect(wrapper.find('.text-warning').exists()).toBe(true)
    expect(wrapper.find('.badge-critical, .pill-critical').exists()).toBe(false)
  })

  it('says nothing extra when pace is on or under budget', () => {
    usageData.value = {
      plans: [
        usage({
          pace: {
            expected_fraction: 0.5,
            delta_fraction: 0.01,
            projected_at_cycle_end_fraction: 0.52,
            exhausts_at: null,
          },
        }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('Running ahead of pace')
  })
})
