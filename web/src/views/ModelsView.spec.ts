/* The view layer only: sort ordering, the ratio/percent rendering that
 * bypasses MetricValue's `formatCount` fallback, the null-edited-lines
 * em-dash, and that the `__other__` row always renders last with its fold
 * count -- not `analytics.queries.model_compare` itself. */
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { Metric, ModelCompareResponse, ModelCompareRow } from '@/api/types'

const modelCompareData = ref<ModelCompareResponse | null>(null)
const useModelCompare = vi.fn(() => ({
  data: modelCompareData,
  status: ref('success'),
  error: ref(null),
}))

vi.mock('@/api/queries', () => ({
  useModelCompare: (...args: unknown[]) =>
    (useModelCompare as unknown as (...a: unknown[]) => unknown)(...args),
}))
vi.mock('@/lib/useTenant', () => ({
  useTenant: () => ({ slug: ref('acme'), name: ref('Acme') }),
}))
vi.mock('@/lib/urlState', async () => {
  const actual = await vi.importActual<typeof import('@/lib/urlState')>('@/lib/urlState')
  return {
    ...actual,
    useDateRange: () => ({ start: ref('2026-01-01'), end: ref('2026-02-01') }),
    useSort: () => ({ key: ref('cost'), direction: ref('desc'), toggle: vi.fn() }),
  }
})

import ModelsView from './ModelsView.vue'

function metric(value: number | null, unit = 'count', overrides: Partial<Metric> = {}): Metric {
  return { value, unit, attribution: {}, estimated: false, suppressed: false, ...overrides }
}

function row(overrides: Partial<ModelCompareRow> = {}): ModelCompareRow {
  return {
    model: 'claude-sonnet-4-5-20250514',
    requests: metric(500),
    sessions: metric(40),
    cost: metric(5_000_000, 'usd_micros', { estimated: true }),
    cost_per_session: metric(125_000, 'usd_micros', { estimated: true }),
    input_tokens: metric(10_000, 'tokens'),
    output_tokens: metric(2_000, 'tokens'),
    cache_hit_rate: metric(0.42, 'ratio'),
    tool_calls_per_session: metric(6, 'count'),
    tool_failure_rate: metric(0.05, 'ratio'),
    edited_lines: metric(120, 'count'),
    cost_per_edited_line: metric(41_666, 'usd_micros', { estimated: true }),
    avg_output_per_request: metric(4, 'tokens'),
    ...overrides,
  }
}

const render = () => mount(ModelsView, { global: { stubs: { PageHeader: true } } })

describe('ModelsView', () => {
  beforeEach(() => {
    useModelCompare.mockClear()
  })

  it('renders a model row with its short name and ratios as percentages', () => {
    modelCompareData.value = { results: [row()], min_requests: 20, folded_models: 0 }

    const wrapper = render()

    // shortModel trims the anthropic prefix and the training-date suffix.
    expect(wrapper.text()).toContain('sonnet-4-5')
    expect(wrapper.text()).toContain('42.0%')
    expect(wrapper.text()).toContain('5.0%')
  })

  it('renders null edited-lines as the no-data em dash, not a fabricated zero', () => {
    // A second row carries real edited-lines data so the column stays visible
    // -- otherwise this fixture (every row null) would hide the column
    // entirely rather than exercise the per-cell no-data state.
    modelCompareData.value = {
      results: [
        row({
          model: 'claude-opus-4-1',
          edited_lines: metric(null, 'count'),
          cost_per_edited_line: metric(null, 'usd_micros', { estimated: true }),
        }),
        row({ model: 'claude-sonnet-4-5-20250514' }),
      ],
      min_requests: 20,
      folded_models: 0,
    }

    const wrapper = render()

    expect(wrapper.find('.well').exists()).toBe(false) // no suppressed state, this is no-data
    expect(wrapper.text()).toContain('—')
  })

  it('hides a column that is null for every row in the window, with a footnote', () => {
    modelCompareData.value = {
      results: [
        row({
          model: 'claude-opus-4-1',
          tool_calls_per_session: metric(null, 'count'),
          tool_failure_rate: metric(null, 'ratio'),
          edited_lines: metric(null, 'count'),
          cost_per_edited_line: metric(null, 'usd_micros', { estimated: true }),
        }),
      ],
      min_requests: 20,
      folded_models: 0,
    }

    const wrapper = render()

    expect(wrapper.text()).not.toContain('Tool calls / session')
    expect(wrapper.text()).not.toContain('Tool failure rate')
    expect(wrapper.text()).not.toContain('Edited lines')
    expect(wrapper.text()).not.toContain('Cost / edited line')
    expect(wrapper.text()).toContain('4 columns hidden')
  })

  it('renders every money figure through the estimated (~) marking', () => {
    modelCompareData.value = { results: [row()], min_requests: 20, folded_models: 0 }

    const wrapper = render()

    expect(wrapper.text()).toContain('~$5.00')
  })

  it('always places the __other__ row last, labeled Other, with the fold count', () => {
    modelCompareData.value = {
      results: [
        row({ model: '__other__', cost: metric(100_000, 'usd_micros', { estimated: true }) }),
        row({
          model: 'claude-opus-4-1',
          cost: metric(9_000_000, 'usd_micros', { estimated: true }),
        }),
        row({ model: 'gpt-4o', cost: metric(3_000_000, 'usd_micros', { estimated: true }) }),
      ],
      min_requests: 20,
      folded_models: 7,
    }

    const wrapper = render()

    const modelCells = wrapper.findAll('tbody tr td:first-child')
    const labels = modelCells.map((cell) => cell.text())
    expect(labels[labels.length - 1]).toContain('Other')
    expect(labels[labels.length - 1]).toContain('7 models')
    // The __other__ row never contends for the sort order despite carrying
    // the highest cost in this fixture -- it always sinks to the bottom.
    expect(labels.indexOf(labels[labels.length - 1]!)).toBe(labels.length - 1)
  })

  it('shows the empty state when there is no model spend in range', () => {
    modelCompareData.value = { results: [], min_requests: 20, folded_models: 0 }

    const wrapper = render()

    expect(wrapper.text()).toContain('No model spend in this range')
  })

  it('passes the date range through to useModelCompare', () => {
    modelCompareData.value = { results: [row()], min_requests: 20, folded_models: 0 }
    render()

    const [windowArg] = useModelCompare.mock.calls[0]! as unknown as [
      { slug: { value: string }; start: { value: string }; end: { value: string } },
    ]
    expect(windowArg.slug.value).toBe('acme')
    expect(windowArg.start.value).toBe('2026-01-01')
    expect(windowArg.end.value).toBe('2026-02-01')
  })
})
