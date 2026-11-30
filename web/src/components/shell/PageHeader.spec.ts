import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import PageHeader from './PageHeader.vue'

// `showRange: false` keeps this focused on the header text -- DateRangeControl
// reads the route's query string and pulls in vue-router, which is irrelevant
// to whether the org label renders.
const render = (props: Record<string, unknown> = {}) =>
  mount(PageHeader, { props: { title: 'Overview', showRange: false, ...props } })

describe('PageHeader', () => {
  it('renders the org label when org is passed', () => {
    // `RepositoriesView` and `SubjectDetailView` once passed `:eyebrow=`,
    // a prop this component has never declared -- Vue silently drops an
    // undeclared prop, so the org label vanished with no error anywhere.
    // This pins the prop name so a rename can't do that again.
    const wrapper = render({ org: 'Acme Corp' })

    expect(wrapper.text()).toContain('Acme Corp')
  })

  it('renders nothing extra when org is absent', () => {
    const wrapper = render()

    expect(wrapper.text()).not.toContain('Acme Corp')
    expect(wrapper.find('p.text-xs').exists()).toBe(false)
  })

  it('ignores an unknown prop like the old :eyebrow= instead of rendering it', () => {
    const wrapper = mount(PageHeader, {
      props: { title: 'Overview', showRange: false, eyebrow: 'Acme Corp' } as never,
    })

    expect(wrapper.text()).not.toContain('Acme Corp')
  })

  it('still renders the title and subtitle', () => {
    const wrapper = render({ title: 'Repositories', subtitle: 'Where the money went.' })

    expect(wrapper.text()).toContain('Repositories')
    expect(wrapper.text()).toContain('Where the money went.')
  })
})
