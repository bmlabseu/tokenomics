<script setup lang="ts">
/* Spend per team, plus the reserved rows that make the columns add up.
 *
 * Teams smaller than `min_group_size` never cross the ClickHouse boundary, so
 * this page cannot show them and cannot count them. That absence is stated
 * rather than left for the reader to notice the totals do not tie out. */
import { computed } from 'vue'

import { useTeams } from '@/api/queries'
import PageHeader from '@/components/shell/PageHeader.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { bucketDetail, bucketLabel, isReserved } from '@/lib/buckets'
import { formatCount, formatShare, formatUsd, micros } from '@/lib/format'
import { compareBy, useDateRange, useSort } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
const { start, end } = useDateRange()
const query = useTeams({ slug, start, end })

const { key: sortKey, direction, toggle } = useSort('cost')

const COLUMNS = [
  { key: 'team_id', label: 'Team', numeric: false },
  { key: 'cost', label: 'Cost', numeric: true },
  { key: 'share', label: 'Share', numeric: true },
  { key: 'developers', label: 'Developers', numeric: true },
  { key: 'sessions', label: 'Sessions', numeric: true },
  { key: 'input_tokens', label: 'Input', numeric: true },
  { key: 'output_tokens', label: 'Output', numeric: true },
] as const

const total = computed(() =>
  (query.data.value?.results ?? []).reduce((sum, row) => sum + (row.cost.value ?? 0), 0),
)

const rows = computed(() => {
  const source = query.data.value?.results ?? []
  const read = (row: (typeof source)[number]) => {
    switch (sortKey.value) {
      case 'team_id':
        return row.team_id
      case 'developers':
        return row.developers
      case 'sessions':
        return row.sessions
      case 'input_tokens':
        return row.input_tokens.value
      case 'output_tokens':
        return row.output_tokens.value
      default:
        return row.cost.value
    }
  }
  return compareBy(source, read, direction.value)
})

const minGroup = computed(() => query.data.value?.min_group_size ?? 1)
</script>

<template>
  <div>
    <PageHeader
      title="Teams"
      :org="name"
      subtitle="Rollups that survive a works-council conversation."
    />

    <div class="p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <AppPanel flush>
          <template #actions>
            <span class="text-sm num text-muted">
              {{ formatUsd(micros(total), { estimated: true }) }} total
            </span>
          </template>

          <table class="w-full">
            <thead>
              <tr>
                <th
                  v-for="column in COLUMNS"
                  :key="column.key"
                  class="th"
                  :class="column.numeric ? 'num' : 'text-left'"
                >
                  <button
                    v-if="column.key !== 'share'"
                    type="button"
                    class="sort"
                    @click="toggle(column.key)"
                  >
                    {{ column.label }}
                    <span v-if="sortKey === column.key" aria-hidden="true">
                      {{ direction === 'asc' ? '↑' : '↓' }}
                    </span>
                  </button>
                  <span v-else>{{ column.label }}</span>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.team_id" class="row">
                <td class="td">
                  <span
                    v-if="isReserved(row.team_id)"
                    class="reserved"
                    :title="bucketDetail(row.team_id)"
                  >
                    {{ bucketLabel(row.team_id) }}
                  </span>
                  <span v-else>{{ row.team_id }}</span>
                  <span v-if="row.shared_method" class="ml-2 text-xs text-faint">
                    incl. shared ({{ row.shared_method }})
                  </span>
                </td>
                <td class="td num text-strong"><MetricValue :metric="row.cost" /></td>
                <td class="td num text-muted">
                  {{ formatShare(row.cost.value ?? 0, total) }}
                </td>
                <td class="td num">
                  <SuppressedCell
                    v-if="row.developers === 0"
                    state="suppressed"
                    :min-group-size="minGroup"
                  />
                  <span v-else>{{ formatCount(row.developers) }}</span>
                </td>
                <td class="td num">{{ formatCount(row.sessions) }}</td>
                <td class="td num text-muted"><MetricValue :metric="row.input_tokens" /></td>
                <td class="td num text-muted"><MetricValue :metric="row.output_tokens" /></td>
              </tr>
            </tbody>
          </table>

          <p v-if="!rows.length" class="py-10 text-center text-sm text-muted">
            No team activity in this range.
          </p>
        </AppPanel>

        <p v-if="minGroup > 1" class="mt-3 flex items-start gap-2 text-sm text-muted">
          <SuppressedCell state="suppressed" :min-group-size="minGroup" />
          <span class="max-w-2xl">
            Teams with fewer than {{ minGroup }} developers are withheld, and their spend is not
            in the total above. The filter runs where the numbers are computed, so those rows
            never reach this page.
          </span>
        </p>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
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

/* Reserved keys are real rows, so they are styled as data -- just marked as
 * not being a team someone can go and talk to. */
.reserved {
  padding: 1px 6px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
}
</style>
