<script setup lang="ts">
/* Production-agent spend: the other subject in docs/subject-model.md.
 *
 * Deliberately not built on DevelopersView's suppression branch -- there is
 * none here. A service name is declared, not inferred, so there is no
 * individual-reporting floor and no policy state to render; every row this
 * endpoint returns is shown, always. */
import { computed, ref } from 'vue'

import { useAgents } from '@/api/queries'
import type { AgentRow } from '@/api/types'
import PageHeader from '@/components/shell/PageHeader.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatCount } from '@/lib/format'
import { compareBy, useDateRange, useSort } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
const { start, end } = useDateRange()

const environment = ref('')
const team = ref('')

const query = useAgents(
  { slug, start, end },
  computed(() => environment.value || null),
  computed(() => team.value || null),
)

const { key: sortKey, direction, toggle } = useSort('cost')

const COLUMNS = [
  { key: 'agent_service', label: 'Service', numeric: false },
  { key: 'agent_environment', label: 'Environment', numeric: false },
  { key: 'owning_team', label: 'Owning team', numeric: false },
  { key: 'model', label: 'Model', numeric: false },
  { key: 'cost', label: 'Cost', numeric: true },
  { key: 'requests', label: 'Requests', numeric: true },
  { key: 'input_tokens', label: 'Input', numeric: true },
  { key: 'output_tokens', label: 'Output', numeric: true },
  { key: 'customers', label: 'Customers', numeric: true },
] as const

// The distinct environments and teams seen this window, so the filters are
// choices the data actually has rather than free text guessing at a value.
const environments = computed(() => {
  const seen = new Set((query.data.value?.results ?? []).map((row) => row.agent_environment))
  return [...seen].filter(Boolean).sort()
})
const teams = computed(() => {
  const seen = new Set((query.data.value?.results ?? []).map((row) => row.owning_team))
  return [...seen].filter(Boolean).sort()
})

const rows = computed(() => {
  const source = query.data.value?.results ?? []
  const read = (row: AgentRow) => {
    switch (sortKey.value) {
      case 'agent_service':
        return row.agent_service
      case 'agent_environment':
        return row.agent_environment
      case 'owning_team':
        return row.owning_team
      case 'model':
        return row.model
      case 'requests':
        return row.requests
      case 'input_tokens':
        return row.input_tokens.value
      case 'output_tokens':
        return row.output_tokens.value
      case 'customers':
        return row.customers
      default:
        return row.cost.value
    }
  }
  return compareBy(source, read, direction.value)
})
</script>

<template>
  <div>
    <PageHeader
      title="Agents"
      :org="name"
      subtitle="Spend by declared production service — CI bots, scheduled jobs, and other agents that run without a person at the keyboard."
    />

    <div class="p-6">
      <div class="mb-4 flex flex-wrap items-center gap-3">
        <label class="flex items-center gap-2 text-sm text-muted">
          Environment
          <select v-model="environment" class="select">
            <option value="">All</option>
            <option v-for="env in environments" :key="env" :value="env">{{ env }}</option>
          </select>
        </label>
        <label class="flex items-center gap-2 text-sm text-muted">
          Owning team
          <select v-model="team" class="select">
            <option value="">All</option>
            <option v-for="t in teams" :key="t" :value="t">{{ t }}</option>
          </select>
        </label>
      </div>

      <StateBlock
        :status="query.status.value"
        :error="query.error.value"
        :empty="query.status.value === 'success' && rows.length === 0"
        empty-title="No agent spend in this range"
        empty-detail="Connect LiteLLM under Settings → Connectors, or widen the date range."
      >
        <AppPanel flush>
          <table class="w-full">
            <thead>
              <tr>
                <th
                  v-for="column in COLUMNS"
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
              <tr
                v-for="row in rows"
                :key="`${row.agent_service}:${row.agent_environment}:${row.model}`"
                class="row"
              >
                <td class="td text-strong">{{ row.agent_service }}</td>
                <td class="td text-muted">
                  <span v-if="row.agent_environment">{{ row.agent_environment }}</span>
                  <SuppressedCell v-else state="not-applicable" />
                </td>
                <td class="td text-muted">
                  <span v-if="row.owning_team">{{ row.owning_team }}</span>
                  <SuppressedCell v-else state="not-applicable" />
                </td>
                <td class="td text-muted">{{ row.model }}</td>
                <td class="td num text-strong"><MetricValue :metric="row.cost" /></td>
                <td class="td num">{{ formatCount(row.requests) }}</td>
                <td class="td num text-muted"><MetricValue :metric="row.input_tokens" /></td>
                <td class="td num text-muted"><MetricValue :metric="row.output_tokens" /></td>
                <td class="td num">{{ formatCount(row.customers) }}</td>
              </tr>
            </tbody>
          </table>
        </AppPanel>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.select {
  border: 1px solid var(--line);
  border-radius: var(--r-sm);
  background: var(--surface);
  padding: 4px 8px;
  font-size: inherit;
  color: inherit;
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
