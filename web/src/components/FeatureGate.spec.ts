import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

const featureFlags = ref<Record<string, boolean>>({})
const pluginFeatures = ref<string[]>([])

vi.mock('@/stores/session', () => ({
  useSessionStore: () => ({
    hasFeature: (name: string) => featureFlags.value[name] === true,
    me: { plugin_features: pluginFeatures.value },
  }),
}))

import FeatureGate from './FeatureGate.vue'

describe('FeatureGate', () => {
  it('renders the default slot when the flag is enabled', () => {
    featureFlags.value = { 'organizations:audit-log': true }
    const wrapper = mount(FeatureGate, {
      props: { name: 'organizations:audit-log' },
      slots: { default: '<p>unlocked content</p>' },
    })
    expect(wrapper.text()).toContain('unlocked content')
  })

  it('renders the default locked panel when the flag is disabled', () => {
    featureFlags.value = { 'organizations:sso': false }
    pluginFeatures.value = []
    const wrapper = mount(FeatureGate, {
      props: { name: 'organizations:sso' },
      slots: { default: '<p>unlocked content</p>' },
    })
    expect(wrapper.text()).not.toContain('unlocked content')
    expect(wrapper.text()).toContain('Sso')
    expect(wrapper.text()).toContain('Available on Tokenomics Cloud')
  })

  it('prefers an explicit title over the prettified flag name', () => {
    featureFlags.value = { 'organizations:sso': false }
    const wrapper = mount(FeatureGate, {
      props: { name: 'organizations:sso', title: 'Single sign-on' },
    })
    expect(wrapper.text()).toContain('Single sign-on')
  })

  it('says "not included on this plan" when a plugin is installed but not entitled', () => {
    featureFlags.value = { 'organizations:sso': false }
    pluginFeatures.value = ['organizations:sso']
    const wrapper = mount(FeatureGate, { props: { name: 'organizations:sso' } })

    expect(wrapper.text()).toContain('Not included on this plan')
    expect(wrapper.text()).not.toContain('Available on Tokenomics Cloud')
    expect(wrapper.find('a').exists()).toBe(false)
  })

  it('renders a custom #locked slot instead of the default panel', () => {
    featureFlags.value = { 'organizations:audit-log': false }
    const wrapper = mount(FeatureGate, {
      props: { name: 'organizations:audit-log' },
      slots: { locked: '<p>custom fallback copy</p>' },
    })
    expect(wrapper.text()).toContain('custom fallback copy')
    expect(wrapper.text()).not.toContain('Available on Tokenomics Cloud')
  })
})
