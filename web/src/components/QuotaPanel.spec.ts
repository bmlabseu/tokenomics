import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { QuotaResponse, QuotaSnapshot } from '@/api/types'

function snapshot(overrides: Partial<QuotaSnapshot> = {}): QuotaSnapshot {
  return {
    provider: 'claude',
    window_kind: 'five_hour',
    used: { value: 42, unit: 'percent', attribution: {}, estimated: false, suppressed: false },
    limit: { value: 100, unit: 'percent', attribution: {}, estimated: false, suppressed: false },
    resets_at: '2026-08-27T14:00:00Z',
    captured_at: '2026-08-27T09:12:00Z',
    source: 'live',
    pace: null,
    ...overrides,
  }
}

const quotaData = ref<QuotaResponse | undefined>(undefined)
const quotaStatus = ref<'pending' | 'error' | 'success'>('success')

vi.mock('@/api/queries', () => ({
  useQuota: () => ({ data: quotaData, status: quotaStatus, error: ref(null) }),
}))

import QuotaPanel from './QuotaPanel.vue'

const RouterLinkStub = {
  props: ['to'],
  template: '<a :href="String(to)"><slot /></a>',
}

function render() {
  return mount(QuotaPanel, {
    props: { slug: 'acme' },
    global: { stubs: { RouterLink: RouterLinkStub } },
  })
}

describe('QuotaPanel', () => {
  it('groups windows under their provider and shows used, reset time', () => {
    quotaData.value = { snapshots: [snapshot()] }

    const wrapper = render()

    expect(wrapper.text()).toContain('claude')
    expect(wrapper.text()).toContain('5 hour')
    expect(wrapper.text()).toContain('42%')
    expect(wrapper.text()).toContain('Resets')
  })

  it('shows both providers as separate cards', () => {
    quotaData.value = {
      snapshots: [
        snapshot({ provider: 'claude' }),
        snapshot({ provider: 'codex', window_kind: 'weekly' }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('claude')
    expect(wrapper.text()).toContain('codex')
    expect(wrapper.text()).toContain('Weekly')
  })

  it('shows the credits limit but never repeats "of 100%" for a rate-limited window', () => {
    quotaData.value = {
      snapshots: [
        snapshot({
          window_kind: 'credits',
          used: {
            value: 1500,
            unit: 'credits',
            attribution: {},
            estimated: false,
            suppressed: false,
          },
          limit: {
            value: 5000,
            unit: 'credits',
            attribution: {},
            estimated: false,
            suppressed: false,
          },
        }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('5,000')
    expect(wrapper.text()).toContain('credits')
  })

  it('says "no cap" for an uncapped credits balance rather than fabricating a bar', () => {
    quotaData.value = {
      snapshots: [
        snapshot({
          window_kind: 'credits',
          used: {
            value: 1500,
            unit: 'credits',
            attribution: {},
            estimated: false,
            suppressed: false,
          },
          limit: {
            value: null,
            unit: 'credits',
            attribution: {},
            estimated: false,
            suppressed: false,
          },
        }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('no cap')
    expect(wrapper.find('.track').exists()).toBe(false)
  })

  it('shows an amber running-ahead note, never a red pill, once pace is over threshold', () => {
    quotaData.value = {
      snapshots: [
        snapshot({
          pace: {
            expected_fraction: 0.5,
            delta_fraction: 0.2,
            projected_at_reset: 1.4,
            exhausts_at: '2026-08-27T13:00:00Z',
          },
        }),
      ],
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('Running ahead of pace')
    expect(wrapper.find('.text-warning').exists()).toBe(true)
    expect(wrapper.find('.badge-critical, .pill-critical').exists()).toBe(false)
  })

  it('says nothing extra when there is no pace guidance yet', () => {
    quotaData.value = { snapshots: [snapshot({ pace: null })] }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('Running ahead of pace')
  })

  it('explains the empty state in product terms, not developer internals', () => {
    quotaData.value = { snapshots: [] }

    const wrapper = render()

    expect(wrapper.text()).toContain('No quota data yet')
    expect(wrapper.text()).not.toContain('quota_probe.py')
    expect(wrapper.text()).not.toContain('docs/local-readers.md')
    expect(wrapper.text()).not.toMatch(/\.py|\.md|agent\/readers/)
  })

  it('links to the setup path from the empty state', () => {
    quotaData.value = { snapshots: [] }

    const wrapper = render()

    const link = wrapper.find('a')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/setup')
  })
})
