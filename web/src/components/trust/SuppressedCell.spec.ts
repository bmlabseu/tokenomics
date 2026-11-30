import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import { CIRCLED_SLASH, EM_DASH, MIDDLE_DOT, type NullState } from '@/lib/format'

import SuppressedCell from './SuppressedCell.vue'

const render = (state: NullState, props: Record<string, unknown> = {}) =>
  mount(SuppressedCell, { props: { state, ...props } })

describe('SuppressedCell', () => {
  it('gives each of the five null-ish states a distinct rendering', () => {
    const states: NullState[] = [
      'zero',
      'no-data',
      'not-applicable',
      'suppressed',
      'unattributed',
    ]
    const rendered = states.map((state) => render(state, { value: '$12.00' }).html())
    expect(new Set(rendered).size).toBe(states.length)
  })

  it('draws suppression as a closed door, not a blank cell', () => {
    const wrapper = render('suppressed')
    expect(wrapper.text()).toContain(CIRCLED_SLASH)
    // The inset well is what separates "withheld" from "failed to render".
    expect(wrapper.find('.well').exists()).toBe(true)
  })

  it('names the minimum group size when the policy sets one', () => {
    const wrapper = render('suppressed', { minGroupSize: 5 })
    expect(wrapper.attributes('title')).toContain('5 or more')
  })

  it('uses an em dash for no data and a middle dot for not applicable', () => {
    expect(render('no-data').text()).toContain(EM_DASH)
    expect(render('not-applicable').text()).toContain(MIDDLE_DOT)
    expect(render('no-data').text()).not.toContain(MIDDLE_DOT)
  })

  it('marks unattributed on the number itself, because numbers get screenshotted', () => {
    const wrapper = render('unattributed', { value: '$284.12' })
    expect(wrapper.classes()).toContain('marked-unattributed')
    expect(wrapper.text()).toContain('$284.12')
  })

  it('renders a measured zero as a number, not as a null glyph', () => {
    const wrapper = render('zero', { value: '$0.00' })
    expect(wrapper.text()).toContain('$0.00')
    expect(wrapper.text()).not.toContain(CIRCLED_SLASH)
    expect(wrapper.text()).not.toContain(EM_DASH)
  })

  it('explains itself on hover in every state', () => {
    for (const state of [
      'zero',
      'no-data',
      'not-applicable',
      'suppressed',
      'unattributed',
    ] as const) {
      expect(render(state).attributes('title')).toBeTruthy()
    }
  })

  it('prefers the API-supplied reason over the default copy', () => {
    const wrapper = render('suppressed', { reason: 'Individual reporting is disabled.' })
    expect(wrapper.attributes('title')).toBe('Individual reporting is disabled.')
  })
})
