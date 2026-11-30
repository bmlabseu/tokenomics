import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it } from 'vitest'

import type { Coverage } from '@/api/types'

import CoverageBanner from './CoverageBanner.vue'

/** total 100_000_000 micros = $100.00, so the unattributed share is readable. */
function coverage(unattributedPct: number, total = 100_000_000): Coverage {
  const unattributed = Math.round((total * unattributedPct) / 100)
  const attributed = total - unattributed
  return {
    exact: Math.round(attributed * 0.7),
    inferred_strong: Math.round(attributed * 0.2),
    inferred_weak: attributed - Math.round(attributed * 0.7) - Math.round(attributed * 0.2),
    unattributed,
    total,
    attributed_pct: total ? Number((100 - unattributedPct).toFixed(2)) : null,
  }
}

const RouterLinkStub = {
  props: ['to'],
  template: '<a :href="String(to)"><slot /></a>',
}

const render = (data: Coverage) =>
  mount(CoverageBanner, {
    props: { coverage: data },
    global: { stubs: { RouterLink: RouterLinkStub } },
  })

describe('CoverageBanner thresholds', () => {
  beforeEach(() => localStorage.clear())

  it('shows a chip and nothing else at or above 95%', () => {
    const wrapper = render(coverage(3))
    expect(wrapper.find('section').exists()).toBe(false)
    expect(wrapper.text()).toContain('97.0% attributed')
  })

  it('shows one line between 85 and 95%', () => {
    const wrapper = render(coverage(10))
    expect(wrapper.find('p').exists()).toBe(true)
    expect(wrapper.find('section').exists()).toBe(false)
  })

  it('shows the full banner between 70 and 85%', () => {
    const wrapper = render(coverage(20))
    expect(wrapper.find('section').classes()).toContain('is-warning')
  })

  it('escalates below 70%', () => {
    const wrapper = render(coverage(40))
    expect(wrapper.find('section').classes()).toContain('is-blocking')
  })

  it('renders nothing when there is no spend — no spend is not 0% coverage', () => {
    const empty: Coverage = {
      exact: 0,
      inferred_strong: 0,
      inferred_weak: 0,
      unattributed: 0,
      total: 0,
      attributed_pct: null,
    }
    expect(render(empty).html()).toBe('<!--v-if-->')
  })
})

describe('CoverageBanner copy', () => {
  beforeEach(() => localStorage.clear())

  it('leads with absolute money, not a percentage', () => {
    const wrapper = render(coverage(20))
    const heading = wrapper.find('h3').text()
    expect(heading.startsWith('~$20.00')).toBe(true)
  })

  it('names causes as links', () => {
    const links = render(coverage(20)).findAll('li a')
    expect(links.length).toBeGreaterThanOrEqual(2)
    expect(links.every((link) => link.attributes('href')?.includes('/setup'))).toBe(true)
  })

  it('states the money that will not tie out', () => {
    expect(render(coverage(20)).text()).toContain('will not add up to your invoice')
  })
})

describe('CoverageBanner dismissal', () => {
  beforeEach(() => localStorage.clear())

  it('can be dismissed in the 70-85% band', async () => {
    const wrapper = render(coverage(20))
    await wrapper.find('button.dismiss').trigger('click')
    expect(wrapper.find('section').exists()).toBe(false)
  })

  it('cannot be dismissed below 70%', () => {
    const wrapper = render(coverage(40))
    expect(wrapper.find('button.dismiss').exists()).toBe(false)
  })

  it('does not carry a dismissal down into the blocking band', () => {
    localStorage.setItem('tokenomics.coverage.dismissed.coverage.banner', '1')
    expect(render(coverage(40)).find('section').exists()).toBe(true)
  })
})

describe('CoverageBanner pricing notice', () => {
  beforeEach(() => localStorage.clear())

  it('feature-detects the price-book fields: absent is silently fine', () => {
    // coverage(3) has no `priced_unpriced` at all -- the current, pre-patch
    // response shape. This must render exactly like today, not throw.
    const wrapper = render(coverage(3))
    expect(wrapper.text()).not.toContain('could not be priced')
  })

  it('says nothing when priced_unpriced is present but zero', () => {
    const data = { ...coverage(3), priced_unpriced: 0, unpriced_models: [] }
    expect(render(data).text()).not.toContain('could not be priced')
  })

  it('reports the count and named models when some requests are unpriced', () => {
    const data = {
      ...coverage(3),
      priced_unpriced: 12,
      unpriced_models: [
        {
          provider: 'anthropic',
          model: 'claude-mythos-9',
          first_seen_at: '2026-08-01T00:00:00Z',
        },
      ],
    }
    const text = render(data).text()
    expect(text).toContain('12')
    expect(text).toContain('could not be priced')
    expect(text).toContain('claude-mythos-9')
  })

  it('still renders truly nothing when there is no spend and nothing is unpriced', () => {
    const empty = {
      exact: 0,
      inferred_strong: 0,
      inferred_weak: 0,
      unattributed: 0,
      total: 0,
      attributed_pct: null,
      priced_unpriced: 0,
      unpriced_models: [],
    }
    expect(render(empty).html()).toBe('<!--v-if-->')
  })

  it('shows the pricing notice even at 100% attribution coverage', () => {
    // Orthogonal concerns: perfect PR attribution says nothing about whether
    // every model on those PRs was priced.
    const data = { ...coverage(0), priced_unpriced: 3, unpriced_models: [] }
    expect(render(data).text()).toContain('could not be priced')
  })
})
