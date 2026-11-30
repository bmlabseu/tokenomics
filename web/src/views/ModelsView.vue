<script setup lang="ts">
/* Per-model spend and behaviour, compared across every model this tenant
 * actually ran in the window -- model grain only.
 *
 * `analytics.queries.model_compare` takes no `Scope`: CLAUDE.md is explicit
 * that person-level suppression does not apply to a model name, so unlike
 * DevelopersView this screen has no policy branch and no excluded-row
 * affordance. The floor that keeps a model with a handful of requests off
 * its own row is a statistics decision enforced in SQL (`MODEL_COMPARE_FLOOR`),
 * not a privacy one -- everything below it is still counted, just folded into
 * the `__other__` row. */
import { computed } from 'vue'

import { useModelCompare } from '@/api/queries'
import type { Metric, ModelCompareRow } from '@/api/types'
import PageHeader from '@/components/shell/PageHeader.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { pluralize } from '@/lib/format'
import { OTHER, shortModel } from '@/lib/series'
import { compareBy, useDateRange, useSort } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
const { start, end } = useDateRange()
const query = useModelCompare({ slug, start, end })

const { key: sortKey, direction, toggle } = useSort('cost')

const COLUMNS = [
  { key: 'model', label: 'Model', numeric: false },
  { key: 'requests', label: 'Requests', numeric: true },
  { key: 'sessions', label: 'Sessions', numeric: true },
  { key: 'cost', label: 'Cost', numeric: true },
  { key: 'cost_per_session', label: 'Cost / session', numeric: true },
  { key: 'cache_hit_rate', label: 'Cache hit rate', numeric: true },
  { key: 'tool_calls_per_session', label: 'Tool calls / session', numeric: true },
  { key: 'tool_failure_rate', label: 'Tool failure rate', numeric: true },
  { key: 'edited_lines', label: 'Edited lines', numeric: true },
  { key: 'cost_per_edited_line', label: 'Cost / edited line', numeric: true },
  { key: 'avg_output_per_request', label: 'Avg output / request', numeric: true },
] as const

// The `__other__` fold is a bookkeeping row, not a data point someone would
// sort to find -- it always renders last, whatever the sort key, the same
// way a spreadsheet's "everything else" row does not reshuffle with the rest.
const namedRows = computed(() =>
  (query.data.value?.results ?? []).filter((r) => r.model !== OTHER),
)
const otherRow = computed(() => query.data.value?.results.find((r) => r.model === OTHER) ?? null)
const foldedCount = computed(() => query.data.value?.folded_models ?? 0)
const minRequests = computed(() => query.data.value?.min_requests ?? 0)

// A column with no value on any row in the window is not "0", it is absent --
// this tenant's agents never reported the underlying signal (e.g. no
// line-edit ranges, no tool-call telemetry). An all-em-dash column reads as
// broken, so it is hidden instead, with a footnote naming what happened.
const OPTIONAL_COLUMNS: ReadonlyArray<{
  key: (typeof COLUMNS)[number]['key']
  label: string
  read: (row: ModelCompareRow) => Metric
}> = [
  {
    key: 'tool_calls_per_session',
    label: 'Tool calls / session',
    read: (row) => row.tool_calls_per_session,
  },
  { key: 'tool_failure_rate', label: 'Tool failure rate', read: (row) => row.tool_failure_rate },
  { key: 'edited_lines', label: 'Edited lines', read: (row) => row.edited_lines },
  {
    key: 'cost_per_edited_line',
    label: 'Cost / edited line',
    read: (row) => row.cost_per_edited_line,
  },
]

const hiddenColumns = computed(() => {
  const allRows = query.data.value?.results ?? []
  if (!allRows.length) return []
  return OPTIONAL_COLUMNS.filter(({ read }) => allRows.every((row) => read(row).value === null))
})

const hiddenKeys = computed(() => new Set(hiddenColumns.value.map((column) => column.key)))
const visibleColumns = computed(() =>
  COLUMNS.filter((column) => !hiddenKeys.value.has(column.key)),
)

const hiddenColumnsNote = computed(() => {
  if (!hiddenColumns.value.length) return ''
  const labels = hiddenColumns.value.map((column) => column.label)
  return `${hiddenColumns.value.length} ${pluralize(hiddenColumns.value.length, 'column', 'columns')} hidden — no ${labels.join(', ').toLowerCase()} data in this range.`
})

function read(row: ModelCompareRow): number | string | null {
  switch (sortKey.value) {
    case 'model':
      return shortModel(row.model)
    case 'requests':
      return row.requests.value
    case 'sessions':
      return row.sessions.value
    case 'cost_per_session':
      return row.cost_per_session.value
    case 'cache_hit_rate':
      return row.cache_hit_rate.value
    case 'tool_calls_per_session':
      return row.tool_calls_per_session.value
    case 'tool_failure_rate':
      return row.tool_failure_rate.value
    case 'edited_lines':
      return row.edited_lines.value
    case 'cost_per_edited_line':
      return row.cost_per_edited_line.value
    case 'avg_output_per_request':
      return row.avg_output_per_request.value
    default:
      return row.cost.value
  }
}

const rows = computed(() => compareBy(namedRows.value, read, direction.value))
</script>

<template>
  <div>
    <PageHeader
      title="Models"
      :org="name"
      subtitle="Spend and behaviour compared across every model this tenant ran in the window -- model grain only."
    />

    <div class="p-6">
      <StateBlock
        :status="query.status.value"
        :error="query.error.value"
        :empty="query.status.value === 'success' && rows.length === 0 && !otherRow"
        empty-title="No model spend in this range"
        empty-detail="Widen the date range, or check that agents are reporting."
      >
        <AppPanel flush>
          <div class="scroll">
            <table class="w-full">
              <thead>
                <tr>
                  <th
                    v-for="column in visibleColumns"
                    :key="column.key"
                    class="th"
                    :class="column.numeric ? 'num' : 'text-left'"
                  >
                    <button type="button" class="sort" @click="toggle(column.key)">
                      {{ column.label }}
                      <span v-if="sortKey === column.key" aria-hidden="true">
                        {{ direction === 'asc' ? '↑' : '↓' }}
                      </span>
                    </button>
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in rows" :key="row.model" class="row">
                  <td class="td text-strong">{{ shortModel(row.model) }}</td>
                  <td class="td num"><MetricValue :metric="row.requests" /></td>
                  <td class="td num"><MetricValue :metric="row.sessions" /></td>
                  <td class="td num text-strong"><MetricValue :metric="row.cost" /></td>
                  <td class="td num"><MetricValue :metric="row.cost_per_session" /></td>
                  <td class="td num"><MetricValue :metric="row.cache_hit_rate" /></td>
                  <td v-if="!hiddenKeys.has('tool_calls_per_session')" class="td num">
                    <MetricValue :metric="row.tool_calls_per_session" />
                  </td>
                  <td v-if="!hiddenKeys.has('tool_failure_rate')" class="td num">
                    <MetricValue :metric="row.tool_failure_rate" />
                  </td>
                  <td v-if="!hiddenKeys.has('edited_lines')" class="td num">
                    <MetricValue :metric="row.edited_lines" />
                  </td>
                  <td v-if="!hiddenKeys.has('cost_per_edited_line')" class="td num">
                    <MetricValue :metric="row.cost_per_edited_line" />
                  </td>
                  <td class="td num"><MetricValue :metric="row.avg_output_per_request" /></td>
                </tr>

                <tr v-if="otherRow" class="row" data-testid="other-row">
                  <td class="td text-muted">
                    Other
                    <span v-if="foldedCount" class="ml-1 text-xs text-faint">
                      ({{ foldedCount }} model{{ foldedCount === 1 ? '' : 's' }} under
                      {{ minRequests }} requests)
                    </span>
                  </td>
                  <td class="td num"><MetricValue :metric="otherRow.requests" /></td>
                  <td class="td num"><MetricValue :metric="otherRow.sessions" /></td>
                  <td class="td num text-strong"><MetricValue :metric="otherRow.cost" /></td>
                  <td class="td num"><MetricValue :metric="otherRow.cost_per_session" /></td>
                  <td class="td num"><MetricValue :metric="otherRow.cache_hit_rate" /></td>
                  <td v-if="!hiddenKeys.has('tool_calls_per_session')" class="td num">
                    <MetricValue :metric="otherRow.tool_calls_per_session" />
                  </td>
                  <td v-if="!hiddenKeys.has('tool_failure_rate')" class="td num">
                    <MetricValue :metric="otherRow.tool_failure_rate" />
                  </td>
                  <td v-if="!hiddenKeys.has('edited_lines')" class="td num">
                    <MetricValue :metric="otherRow.edited_lines" />
                  </td>
                  <td v-if="!hiddenKeys.has('cost_per_edited_line')" class="td num">
                    <MetricValue :metric="otherRow.cost_per_edited_line" />
                  </td>
                  <td class="td num">
                    <MetricValue :metric="otherRow.avg_output_per_request" />
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </AppPanel>
        <p v-if="hiddenColumnsNote" class="mt-2 text-xs text-faint">{{ hiddenColumnsNote }}</p>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.scroll {
  overflow-x: auto;
}

.th {
  height: 28px;
  padding: 0 10px;
  border-bottom: 1px solid var(--line);
  background: rgb(var(--surface-inset-rgb) / 0.55);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  font-weight: 500;
  white-space: nowrap;
}

.sort {
  color: inherit;
  font: inherit;
  white-space: nowrap;
}
.sort:hover {
  color: var(--ink-strong);
}

.row:hover {
  background: rgb(var(--surface-inset-rgb) / 0.7);
}

.td {
  height: var(--row-h);
  padding: 0 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.55);
  font-size: var(--fs-base);
  white-space: nowrap;
}
</style>
