import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { Metric, SessionContext } from '@/api/types'

import ContextMeter from './ContextMeter.vue'

function metric(value: number | null, overrides: Partial<Metric> = {}): Metric {
  return {
    value,
    unit: 'tokens',
    attribution: {},
    estimated: false,
    suppressed: false,
    ...overrides,
  }
}

describe('ContextMeter', () => {
  it('renders the fill percentage and both token counts', () => {
    const context: SessionContext = {
      window: metric(200_000),
      pressure_tokens: metric(50_000),
    }
    const wrapper = mount(ContextMeter, { props: { context } })

    expect(wrapper.text()).toContain('25.0%')
    expect(wrapper.text()).toContain('50,000')
    expect(wrapper.text()).toContain('200,000')
  })

  it('caps the bar at 100% rather than overshooting the track', () => {
    const context: SessionContext = {
      window: metric(1000),
      pressure_tokens: metric(1400),
    }
    const wrapper = mount(ContextMeter, { props: { context } })

    const fill = wrapper.find('.fill')
    expect(fill.attributes('style')).toContain('width: 100%')
  })

  it('renders the closed-door glyph when the figures are suppressed', () => {
    const context: SessionContext = {
      window: metric(0, { suppressed: true }),
      pressure_tokens: metric(0, { suppressed: true }),
    }
    const wrapper = mount(ContextMeter, { props: { context } })

    expect(wrapper.find('.well').exists()).toBe(true)
    expect(wrapper.find('.track').exists()).toBe(false)
  })

  it('renders a no-data state when the window is zero but not suppressed', () => {
    const context: SessionContext = {
      window: metric(0),
      pressure_tokens: metric(0),
    }
    const wrapper = mount(ContextMeter, { props: { context } })

    expect(wrapper.find('.track').exists()).toBe(false)
    expect(wrapper.find('.well').exists()).toBe(false)
  })
})
