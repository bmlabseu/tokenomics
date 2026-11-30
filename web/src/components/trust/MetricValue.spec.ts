import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { Metric } from '@/api/types'

import MetricValue from './MetricValue.vue'

function metric(overrides: Partial<Metric> = {}): Metric {
  return {
    value: 1,
    unit: 'count',
    attribution: {},
    estimated: false,
    suppressed: false,
    ...overrides,
  }
}

const render = (props: { metric: Metric; compact?: boolean; zeroIsMeasured?: boolean }) =>
  mount(MetricValue, { props })

describe('MetricValue', () => {
  describe('unit: ratio', () => {
    it('renders a 0-1 value as a percentage with one decimal', () => {
      const wrapper = render({ metric: metric({ value: 0.42, unit: 'ratio' }) })
      expect(wrapper.text()).toBe('42.0%')
    })

    it('renders a measured zero as 0.0%, not the no-data glyph', () => {
      const wrapper = render({ metric: metric({ value: 0, unit: 'ratio' }) })
      expect(wrapper.text()).toBe('0.0%')
    })

    it('renders null as the no-data em dash, like every other unit', () => {
      const wrapper = render({ metric: metric({ value: null, unit: 'ratio' }) })
      expect(wrapper.find('.well').exists()).toBe(false)
      expect(wrapper.text()).toContain('—')
    })

    it('renders a suppressed ratio as the withheld glyph, not a percentage', () => {
      const wrapper = render({
        metric: metric({ value: 0.42, unit: 'ratio', suppressed: true }),
      })
      expect(wrapper.find('.well').exists()).toBe(true)
      expect(wrapper.text()).not.toContain('42')
    })

    it('rounds to one decimal place', () => {
      const wrapper = render({ metric: metric({ value: 0.4567, unit: 'ratio' }) })
      expect(wrapper.text()).toBe('45.7%')
    })
  })

  describe('the other units, unaffected by the ratio branch', () => {
    it('still renders usd_micros through formatUsd', () => {
      const wrapper = render({
        metric: metric({ value: 5_000_000, unit: 'usd_micros', estimated: true }),
      })
      expect(wrapper.text()).toContain('$5.00')
      expect(wrapper.text()).toContain('~')
    })

    it('still renders tokens through formatTokens', () => {
      const wrapper = render({ metric: metric({ value: 1_500, unit: 'tokens' }) })
      expect(wrapper.text()).not.toBe('')
    })

    it('still falls through to formatCount for an unrecognised unit', () => {
      const wrapper = render({ metric: metric({ value: 7, unit: 'count' }) })
      expect(wrapper.text()).toContain('7')
    })
  })
})
