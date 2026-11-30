import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { AuditEvent, AuditPage } from '@/api/types'

function event(overrides: Partial<AuditEvent> = {}): AuditEvent {
  return {
    id: 1,
    created_at: '2026-08-20T10:00:00Z',
    actor: 'owner@acme.example',
    action: 'policy.changed',
    target_type: 'DataPolicy',
    target_id: '3',
    before: { min_group_size: 5 },
    after: { min_group_size: 3 },
    request_id: null,
    ...overrides,
  }
}

const page = ref<AuditPage | undefined>(undefined)
const status = ref<'pending' | 'error' | 'success'>('success')
const featureFlags = ref<Record<string, boolean>>({})

vi.mock('@/api/queries', () => ({
  useAuditLog: () => ({ data: page, status, error: ref(null) }),
}))
vi.mock('@/stores/session', () => ({
  useSessionStore: () => ({
    hasFeature: (name: string) => featureFlags.value[name] === true,
  }),
}))

import AuditLog from './AuditLog.vue'

function render() {
  return mount(AuditLog, { props: { slug: 'acme' } })
}

describe('AuditLog', () => {
  it('renders one row per event, with the before/after diff', () => {
    page.value = { events: [event()], next_before: null }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('owner@acme.example')
    expect(wrapper.text()).toContain('policy.changed')
    expect(wrapper.text()).toContain('DataPolicy #3')
    expect(wrapper.text()).toContain('5 → 3')
  })

  it('shows a masked value as the literal mask, never the real one', () => {
    page.value = {
      events: [event({ after: { api_key: '***', label: 'onboarding:dev@acme.example' } })],
      next_before: null,
    }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('***')
  })

  it('renders an empty state with nothing recorded yet', () => {
    page.value = { events: [], next_before: null }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('No privileged actions recorded yet')
    expect(wrapper.find('table').exists()).toBe(false)
  })

  it('offers Load older only when there is another page', () => {
    page.value = { events: [event()], next_before: 42 }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.find('button.load-older').exists()).toBe(true)
  })

  it('hides Load older on the last page', () => {
    page.value = { events: [event()], next_before: null }
    status.value = 'success'

    const wrapper = render()

    expect(wrapper.find('button.load-older').exists()).toBe(false)
  })

  it('shows the Cloud affordance when the feature flag is off', () => {
    page.value = { events: [event()], next_before: null }
    status.value = 'success'
    featureFlags.value = { 'organizations:audit-log': false }

    const wrapper = render()

    expect(wrapper.text()).toContain('available on Tokenomics Cloud')
  })

  it('hides the Cloud affordance once the feature is switched on', () => {
    page.value = { events: [event()], next_before: null }
    status.value = 'success'
    featureFlags.value = { 'organizations:audit-log': true }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('available on Tokenomics Cloud')
  })
})
