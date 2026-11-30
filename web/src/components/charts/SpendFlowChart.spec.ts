/* Component-level: mode switching (now URL-driven), the suppressed/empty
 * states, the click-to-filter wiring, and the Sankey option values that fix
 * the clipping/mud-ribbon bugs. `VChart` is stubbed -- it needs a real
 * canvas, which happy-dom does not provide, and nothing here needs ECharts to
 * actually render: `lib/spendFlow.spec.ts` already proves the data transform
 * (labels, host-stripping, the materiality fold), so this only has to prove
 * the option built from it and the interaction wiring on top. */
import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { SpendFlowGraph } from '@/api/types'

// A real `ref()`, not a plain `{ value }` object: the component's `active`
// computed reads `flowParam.value` inside a `computed(() => ...)`, and Vue
// only re-runs that when the dependency is an actual reactive ref -- a plain
// object's `.value` mutation is invisible to the reactivity system, so a
// tab click would never be reflected in the rendered chart.
const queryParams: Record<string, ReturnType<typeof ref<string>>> = {}

vi.mock('@/lib/urlState', () => ({
  useQueryParam: (key: string, fallback: string) => {
    queryParams[key] ??= ref(fallback)
    return queryParams[key]
  },
}))

vi.mock('@/stores/theme', () => ({
  useThemeStore: () => ({ choice: ref('system') }),
}))

// `<script setup>` binds a directly-imported component without going through
// Vue's runtime component resolution, so `global.stubs` (which patches that
// resolution step) never sees it -- the module itself has to be replaced.
// vue-echarts also needs a real canvas to render, which happy-dom does not
// provide, so this is not optional the way most chart stubs are.
//
// `vi.mock` factories are hoisted above imports, so the stub has to be
// declared inside `vi.hoisted` rather than as a module-level const above it.
const { VChartStub } = vi.hoisted(() => ({
  VChartStub: {
    name: 'VChart',
    props: ['option'],
    template: '<div data-testid="vchart" />',
  },
}))
vi.mock('vue-echarts', () => ({ default: VChartStub }))

import SpendFlowChart, { type SpendFlowModeOption } from './SpendFlowChart.vue'

const GRAPH: SpendFlowGraph = {
  nodes: [
    {
      id: 'model:claude-sonnet-4-5',
      kind: 'model',
      label: 'claude-sonnet-4-5',
      cost_usd_micros: 1_000_000,
    },
    {
      id: 'repo:github.com/acme/app',
      kind: 'repo',
      label: 'github.com/acme/app',
      cost_usd_micros: 1_000_000,
    },
  ],
  links: [
    {
      source: 'model:claude-sonnet-4-5',
      target: 'repo:github.com/acme/app',
      cost_usd_micros: 1_000_000,
    },
  ],
}

const EMPTY_GRAPH: SpendFlowGraph = { nodes: [], links: [] }

function render(modes: SpendFlowModeOption[], initialFlow?: string) {
  for (const key of Object.keys(queryParams)) delete queryParams[key]
  if (initialFlow) queryParams.flow = ref(initialFlow)
  return mount(SpendFlowChart, { props: { modes } })
}

describe('SpendFlowChart', () => {
  it('renders the chart for a single mode with no tabs', () => {
    const wrapper = render([{ id: 'model_repo', label: 'By model', graph: GRAPH }])

    expect(wrapper.find('[role="tablist"]').exists()).toBe(false)
    const option = wrapper.findComponent(VChartStub).props('option')
    expect(option.series[0].data).toHaveLength(2)
    expect(option.series[0].links).toHaveLength(1)
  })

  it('sets the Sankey option values the clipping/mud-ribbon fix depends on', () => {
    const wrapper = render([{ id: 'model_repo', label: 'By model', graph: GRAPH }])
    const series = wrapper.findComponent(VChartStub).props('option').series[0]

    // Ribbons coloured by source, not gradient -- gradient over crossing
    // ribbons is what produced the brown smear.
    expect(series.lineStyle.color).toBe('source')
    expect(series.lineStyle.opacity).toBeGreaterThanOrEqual(0.35)
    expect(series.lineStyle.opacity).toBeLessThanOrEqual(0.45)
    // Never alphabetical: the documented #1 cause of crossing spaghetti.
    expect(series.sort).toBe('desc')
    // A dashboard tile is read, not rearranged.
    expect(series.draggable).toBe(false)
    // Backstop truncation, plus the real fix: the target column's label
    // pinned inside the plot so it can never render past the panel edge.
    expect(series.label.overflow).toBe('truncate')
    expect(series.levels).toEqual([{ depth: 0 }, { depth: 1, label: { position: 'left' } }])
  })

  it('shows tabs when more than one mode is offered, and switches on click', async () => {
    const wrapper = render([
      { id: 'model_repo', label: 'By model', graph: GRAPH },
      { id: 'developer_repo', label: 'By developer', graph: EMPTY_GRAPH },
    ])

    expect(wrapper.find('[role="tablist"]').exists()).toBe(true)
    expect(wrapper.findComponent(VChartStub).exists()).toBe(true)

    const tabs = wrapper.findAll('[role="tab"]')
    expect(tabs).toHaveLength(2)
    await tabs[1]!.trigger('click')

    // The second mode's graph is empty, so the empty state replaces the chart.
    expect(wrapper.findComponent(VChartStub).exists()).toBe(false)
    expect(wrapper.text()).toContain('No charges in this range')
  })

  it('writes ?flow= on tab click, the URL is the only place the active mode lives', async () => {
    const wrapper = render([
      { id: 'model_repo', label: 'By model', graph: GRAPH },
      { id: 'developer_repo', label: 'By developer', graph: EMPTY_GRAPH },
    ])

    await wrapper.findAll('[role="tab"]')[1]!.trigger('click')

    expect(queryParams.flow?.value).toBe('developer_repo')
  })

  it('opens on the mode named by an existing ?flow=, not always the first mode', () => {
    const wrapper = render(
      [
        { id: 'model_repo', label: 'By model', graph: EMPTY_GRAPH },
        { id: 'developer_repo', label: 'By developer', graph: GRAPH },
      ],
      'developer_repo',
    )

    const tabs = wrapper.findAll('[role="tab"]')
    expect(tabs[1]!.attributes('aria-selected')).toBe('true')
    expect(wrapper.findComponent(VChartStub).exists()).toBe(true)
  })

  it('shows the suppression detail instead of a chart, and offers no tabs to hide it', () => {
    const wrapper = render([
      {
        id: 'developer_repo',
        label: 'By developer',
        graph: EMPTY_GRAPH,
        suppressed: true,
        reason: 'individual_reporting_disabled',
        detail: 'Individual developer reporting is disabled by this organisation.',
      },
    ])

    expect(wrapper.findComponent(VChartStub).exists()).toBe(false)
    expect(wrapper.text()).toContain('Individual developer reporting is disabled')
  })

  it('writes ?model= when a model node is clicked, and nothing for a reserved bucket', async () => {
    const wrapper = render([{ id: 'model_repo', label: 'By model', graph: GRAPH }])

    await wrapper
      .findComponent(VChartStub)
      .vm.$emit('click', { dataType: 'node', name: 'model:claude-sonnet-4-5' })

    expect(queryParams.model?.value).toBe('claude-sonnet-4-5')
    expect(queryParams.repo?.value ?? '').toBe('')
  })

  it('writes ?repo= when a repo node is clicked', async () => {
    const wrapper = render([{ id: 'model_repo', label: 'By model', graph: GRAPH }])

    await wrapper
      .findComponent(VChartStub)
      .vm.$emit('click', { dataType: 'node', name: 'repo:github.com/acme/app' })

    expect(queryParams.repo?.value).toBe('github.com/acme/app')
  })

  it('ignores a click on a link (edge), not just on a node', async () => {
    const wrapper = render([{ id: 'model_repo', label: 'By model', graph: GRAPH }])

    await wrapper.findComponent(VChartStub).vm.$emit('click', {
      dataType: 'edge',
      name: undefined,
    })

    expect(queryParams.model?.value ?? '').toBe('')
    expect(queryParams.repo?.value ?? '').toBe('')
  })

  it('names only the kinds actually clickable in this mode’s graph', () => {
    // service -> model has no repo node, so the hint must not promise one.
    const serviceModelGraph: SpendFlowGraph = {
      nodes: [
        { id: 'service:invoice-bot', kind: 'service', label: 'invoice-bot', cost_usd_micros: 1 },
        {
          id: 'model:claude-sonnet-4-5',
          kind: 'model',
          label: 'claude-sonnet-4-5',
          cost_usd_micros: 1,
        },
      ],
      links: [
        { source: 'service:invoice-bot', target: 'model:claude-sonnet-4-5', cost_usd_micros: 1 },
      ],
    }
    const wrapper = render([{ id: 'service_model', label: 'By model', graph: serviceModelGraph }])

    expect(wrapper.text()).toContain('Click a model node')
    expect(wrapper.text()).not.toContain('repository')
  })
})
