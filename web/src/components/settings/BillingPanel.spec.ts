import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import { ref } from 'vue'

import type { BillingResponse } from '@/api/types'

function envelope(value: number | null) {
  return { value, unit: 'count', attribution: {}, estimated: false, suppressed: false }
}

function billing(overrides: Partial<BillingResponse> = {}): BillingResponse {
  return {
    plan: {
      code: 'teams',
      name: 'Teams',
      seat_price_micros: 14_990_000,
      included_requests_per_seat: 25_000,
      overage_price_micros_per_100k: 4_990_000,
    },
    status: 'active',
    trial_ends_at: null,
    current_period_start: '2026-08-01',
    current_period_end: '2026-09-01',
    seat_limit: null,
    seats_used: envelope(4),
    requests_used: envelope(1234),
    requests_included: envelope(100_000),
    meter_closed: false,
    ...overrides,
  }
}

const data = ref<BillingResponse | undefined>(undefined)
const status = ref<'pending' | 'error' | 'success'>('success')

vi.mock('@/api/queries', () => ({
  useBilling: () => ({ data, status, error: ref(null) }),
}))

import BillingPanel from './BillingPanel.vue'

function render() {
  return mount(BillingPanel, { props: { slug: 'acme' } })
}

describe('BillingPanel', () => {
  it('renders the plan name and status', () => {
    data.value = billing()
    const wrapper = render()

    expect(wrapper.text()).toContain('Teams')
    expect(wrapper.text()).toContain('Active')
  })

  it('renders seats and requests used', () => {
    data.value = billing()
    const wrapper = render()

    expect(wrapper.text()).toContain('4')
    expect(wrapper.text()).toContain('1,234')
    expect(wrapper.text()).toContain('100,000')
  })

  it('renders a seat limit when the plan has one', () => {
    data.value = billing({ seat_limit: 10 })
    const wrapper = render()

    expect(wrapper.text()).toContain('/ 10')
  })

  it('renders an unrestricted note with no subscription', () => {
    data.value = billing({ plan: null, status: null })
    const wrapper = render()

    expect(wrapper.text()).toContain('No subscription')
  })
})
