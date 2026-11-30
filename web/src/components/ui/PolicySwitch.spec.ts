import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import PolicySwitch from './PolicySwitch.vue'

const render = (props: Record<string, unknown> = {}) =>
  mount(PolicySwitch, {
    props: {
      label: 'Repositories with no remote',
      detail: 'A local checkout.',
      modelValue: false,
      ...props,
    },
  })

describe('PolicySwitch', () => {
  it('emits the new position, not a toggle of the old one', () => {
    // The parent holds the server's answer; echoing an inverted local guess
    // would drift from it the moment a save is refused.
    const wrapper = render({ modelValue: false })
    wrapper.find('input').setValue(true)
    expect(wrapper.emitted('update:modelValue')).toEqual([[true]])
  })

  it('states the reason whenever it is locked, on the face and on hover', () => {
    const wrapper = render({ locked: 'Only an owner can widen this.' })

    expect(wrapper.find('input').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('Only an owner can widen this.')
    expect(wrapper.attributes('title')).toBe('Only an owner can widen this.')
  })

  it('is movable, and explains nothing extra, when it is not locked', () => {
    const wrapper = render()

    expect(wrapper.find('input').attributes('disabled')).toBeUndefined()
    expect(wrapper.attributes('title')).toBeUndefined()
  })

  it('refuses input while its own save is in flight', () => {
    // Two rapid clicks would send two PATCHes and land on whichever answered
    // last, which is not necessarily the one the reader clicked second.
    const wrapper = render({ busy: true })

    expect(wrapper.find('input').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('saving')
  })
})
