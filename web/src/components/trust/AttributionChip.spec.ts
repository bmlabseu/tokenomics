import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import AttributionChip from './AttributionChip.vue'

const bars = (wrapper: ReturnType<typeof mount>) => wrapper.findAll('span[class*="bar-"]')
const filled = (wrapper: ReturnType<typeof mount>) =>
  bars(wrapper).filter((bar) => !bar.classes().includes('bar-empty')).length

describe('AttributionChip', () => {
  it('always draws three bars', () => {
    for (const rung of ['exact', 'inferred_strong', 'inferred_weak', 'unattributed'] as const) {
      expect(bars(mount(AttributionChip, { props: { rung } })).length).toBe(3)
    }
  })

  it('encodes the rung as a filled count', () => {
    expect(filled(mount(AttributionChip, { props: { rung: 'exact' } }))).toBe(3)
    expect(filled(mount(AttributionChip, { props: { rung: 'inferred_strong' } }))).toBe(2)
    expect(filled(mount(AttributionChip, { props: { rung: 'inferred_weak' } }))).toBe(1)
    expect(filled(mount(AttributionChip, { props: { rung: 'unattributed' } }))).toBe(0)
  })

  it('draws the zero state deliberately, so it cannot read as a failed render', () => {
    const wrapper = mount(AttributionChip, { props: { rung: 'unattributed' } })
    expect(bars(wrapper).every((bar) => bar.classes().includes('bar-none'))).toBe(true)
  })

  it('does not colour exact green — confidence is not quality', () => {
    const wrapper = mount(AttributionChip, { props: { rung: 'exact' } })
    const classes = bars(wrapper)
      .flatMap((bar) => bar.classes())
      .join(' ')
    expect(classes).not.toMatch(/positive|success|green/)
    expect(classes).toContain('bar-exact')
  })

  it('picks the dominant rung from a cost breakdown', () => {
    const wrapper = mount(AttributionChip, {
      props: { attribution: { exact: 100, inferred_strong: 900, inferred_weak: 10 } },
    })
    expect(filled(wrapper)).toBe(2)
  })

  it('treats an absent breakdown as unattributed, never as exact', () => {
    expect(filled(mount(AttributionChip, { props: { attribution: {} } }))).toBe(0)
  })

  it('carries the rung in an accessible label, not only in colour', () => {
    const wrapper = mount(AttributionChip, { props: { rung: 'inferred_weak' } })
    expect(wrapper.attributes('aria-label')).toContain('Inferred from overlap')
  })

  it('reports the breakdown in the tooltip', () => {
    const wrapper = mount(AttributionChip, {
      props: { attribution: { exact: 750_000_000, inferred_weak: 250_000_000 } },
    })
    const title = wrapper.attributes('title') ?? ''
    expect(title).toContain('~$750.00')
    expect(title).toContain('75%')
  })

  it('flags a mixed figure so one label cannot overstate a spread', () => {
    const wrapper = mount(AttributionChip, {
      props: { attribution: { exact: 600, inferred_weak: 400 }, showLabel: true },
    })
    expect(wrapper.text()).toContain('mixed')
  })
})
