<script setup lang="ts">
/* One spend-flow Sankey, with a mode toggle across every flow the panel
 * offers -- person model/repo, person developer/repo, agent service/model,
 * agent service/repo-or-PR. The four flows are never combined into one
 * graph: a repo node's total would otherwise double-count the same
 * underlying spend once from each axis, which is exactly the kind of
 * silently-wrong number this product exists to not produce. Only one mode's
 * graph is ever handed to ECharts at a time. */
import { SankeyChart } from 'echarts/charts'
import { TooltipComponent } from 'echarts/components'
import { use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import type { ECElementEvent } from 'echarts'
import { computed } from 'vue'
import VChart from 'vue-echarts'

import type { SpendFlowGraph } from '@/api/types'
import { useChartPalette } from '@/components/charts/palette'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatUsd, micros } from '@/lib/format'
import { resolveToken } from '@/lib/series'
import { buildSpendFlowChart, type SpendFlowChartNode } from '@/lib/spendFlow'
import { useQueryParam } from '@/lib/urlState'

use([SankeyChart, TooltipComponent, CanvasRenderer])

export interface SpendFlowModeOption {
  id: string
  label: string
  graph: SpendFlowGraph | undefined
  suppressed?: boolean
  reason?: string
  detail?: string
}

const props = defineProps<{ modes: SpendFlowModeOption[] }>()

// ?model=/?repo= -- the only cross-panel filters a Sankey click drives. The
// chart never re-queries itself on a click (invariant 12): this only ever
// writes the URL, and siblings elsewhere on the page read it back.
const modelParam = useQueryParam('model', '')
const repoParam = useQueryParam('repo', '')

// `?flow=` -- the mode toggle used to be a local `ref`, the one piece of view
// state in this app that wasn't in the URL. A shared link or a reload must
// reopen on the same flow the person was looking at.
const flowParam = useQueryParam('flow', props.modes[0]?.id ?? '')

const active = computed(
  () => props.modes.find((mode) => mode.id === flowParam.value) ?? props.modes[0],
)

const chart = computed(() => buildSpendFlowChart(active.value?.graph))

const { palette, fontFamily } = useChartPalette()

const nodesById = computed(() => new Map(chart.value.nodes.map((n) => [n.id, n])))

// Sankey label width/overflow, shared by the source-column default position
// and the target-column override below -- see the `levels` entry.
const LABEL_WIDTH = 170

const option = computed(() => ({
  animationDuration: 260,
  tooltip: {
    trigger: 'item',
    triggerOn: 'mousemove',
    backgroundColor: palette.value.surface,
    borderColor: palette.value.line,
    borderWidth: 1,
    padding: [8, 10],
    textStyle: { color: palette.value.ink, fontSize: 12, fontFamily },
    formatter: (params: {
      dataType: 'node' | 'edge'
      data: { name?: string; source?: string; target?: string; value: number }
    }) => {
      // No estimated marker inline: the panel subtitle already says every
      // figure here is estimated, the same convention CostOverTimeChart uses.
      const value = formatUsd(micros(Math.round(params.data.value * 1_000_000)))
      if (params.dataType === 'edge') {
        const from = nodesById.value.get(params.data.source ?? '')?.label ?? params.data.source
        const to = nodesById.value.get(params.data.target ?? '')?.label ?? params.data.target
        // Full, untruncated label text -- the on-canvas label may be cut by
        // `overflow: 'truncate'` below, the tooltip never is.
        return `${from} → ${to}<br/><b>${value}</b>`
      }
      const node = nodesById.value.get(params.data.name ?? '')
      return `${node?.label ?? params.data.name}<br/><b>${value}</b>`
    },
  },
  series: [
    {
      type: 'sankey',
      // Tighter than the ECharts default 20% right gutter, not wider: that
      // default exists to hold labels drawn *outside* the plot, and the
      // `levels` entry below draws the target column's labels inside it
      // instead. Reserving the gutter anyway left ~200px of dead space to
      // the right of the target nodes and squeezed every ribbon for it.
      left: '2%',
      right: 24,
      top: '5%',
      bottom: '5%',
      nodeWidth: 14,
      nodeGap: 10,
      layoutIterations: 32,
      // Explicit, not just "it's the default": alphabetical is the
      // documented #1 cause of a Sankey turning into crossing spaghetti, and
      // this must never regress to it.
      sort: 'desc',
      // A dashboard tile is read, not rearranged. Dragging a node here is an
      // accidental click, not a feature anyone asked for.
      draggable: false,
      emphasis: { focus: 'adjacency' },
      // 'source', never 'gradient': a gradient gets nobody anything on a
      // ribbon this short, and across a dozen crossing ribbons it is what
      // turns the whole diagram into undifferentiated brown. `focus:
      // 'adjacency'` above already isolates a flow on hover for free --
      // ECharts' generic blur state drops everything else to 10% of this
      // value, so no separate low resting opacity needs to be hand-tuned.
      lineStyle: { color: 'source', opacity: 0.4, curveness: 0.5 },
      label: {
        color: palette.value.ink,
        fontSize: 11,
        fontFamily,
        // Backstop, not the fix -- `levels` below moves the target column's
        // label off the edge entirely. This only catches whatever still runs
        // long after that (a very long developer name, a deep monorepo path).
        overflow: 'truncate',
        width: LABEL_WIDTH,
        formatter: (params: { name: string }) =>
          nodesById.value.get(params.name)?.label ?? params.name,
      },
      // This graph is always exactly two columns (source kind -> target
      // kind), so depth 0 is the source side and depth 1 is the target side.
      // The target column's default label position ('right', i.e. off the
      // right edge of the rightmost node) is what clipped every repo label;
      // 'left' draws it against the inside of the node instead, so it can
      // never leave the plot no matter how long it is.
      levels: [{ depth: 0 }, { depth: 1, label: { position: 'left' } }],
      data: chart.value.nodes.map((node) => ({
        name: node.id,
        value: node.valueUsd,
        itemStyle: { color: resolveToken(node.colorToken) },
      })),
      links: chart.value.links.map((link) => ({
        source: link.source,
        target: link.target,
        value: link.valueUsd,
      })),
    },
  ],
}))

function onClick(params: ECElementEvent) {
  if (params.dataType !== 'node' || typeof params.name !== 'string') return
  const node: SpendFlowChartNode | undefined = nodesById.value.get(params.name)
  if (!node?.filterKey) return
  if (node.filterKey === 'model') modelParam.value = node.filterValue
  else if (node.filterKey === 'repo') repoParam.value = node.filterValue
}

// Whichever of model/repo actually appears in this mode's graph -- a service
// -> model flow has no repo node to click, and the hint must not promise one.
const clickableKinds = computed(() => {
  const kinds = new Set(chart.value.nodes.map((node) => node.filterKey))
  const words: string[] = []
  if (kinds.has('model')) words.push('model')
  if (kinds.has('repo')) words.push('repository')
  return words.join(' or ')
})
</script>

<template>
  <div class="spend-flow">
    <div v-if="modes.length > 1" class="tabs" role="tablist">
      <button
        v-for="mode in modes"
        :key="mode.id"
        type="button"
        role="tab"
        :aria-selected="mode.id === active?.id"
        class="tab"
        :class="{ active: mode.id === active?.id }"
        @click="flowParam = mode.id"
      >
        {{ mode.label }}
      </button>
    </div>

    <StateBlock
      status="success"
      :empty="Boolean(active?.suppressed) || chart.nodes.length === 0"
      :empty-title="
        active?.suppressed ? 'Individual reporting is off' : 'No charges in this range'
      "
      :empty-detail="
        active?.suppressed
          ? (active.detail ??
            'Individual reporting is disabled by this organisation’s data policy.')
          : 'Once an agent reports against this flow, it appears here the same day.'
      "
    >
      <VChart class="chart" :option="option" autoresize @click="onClick" />
    </StateBlock>

    <p
      v-if="!active?.suppressed && chart.nodes.length > 0 && clickableKinds"
      class="hint text-xs text-faint"
    >
      Click a {{ clickableKinds }} node to filter the rest of this page.
    </p>
  </div>
</template>

<style scoped>
.spend-flow {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.tab {
  padding: 4px 10px;
  font-size: 12px;
  border-radius: var(--r-md, 6px);
  border: 1px solid var(--line);
  background: transparent;
  color: rgb(var(--ink-muted-rgb));
}

.tab.active {
  background: var(--surface-inset, rgb(var(--surface-inset-rgb) / 0.6));
  color: rgb(var(--ink-strong-rgb));
}

/* Not a Tailwind height utility: vue-echarts ships an unlayered
 * `.echarts { height: 100% }`, which beats anything in `@layer utilities`, so
 * a scoped rule (also unlayered) is what actually wins here. */
.chart {
  width: 100%;
  height: 320px;
}
</style>
