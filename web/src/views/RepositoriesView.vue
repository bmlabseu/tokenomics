<script setup lang="ts">
/* Where the spend actually goes, pull request or not.
 *
 * One row per repository. Not per branch, and not per developer either: both
 * of those made a repository occupy as many rows as it had branches or people
 * and never once state what the repository itself cost. Who worked on it is a
 * column of faces, which is the part a reader scans for anyway.
 *
 * The per-PR page answers "what did this change cost". Most agent work never
 * reaches a pull request -- a real week here was entirely branch work across
 * four repositories -- so a breakdown that only counts PR-linked spend reports
 * a fraction of what a team did. The `PRs` column carries that distinction
 * rather than hiding it: zero is a fact about the work, not a gap in the data. */
import { computed } from 'vue'
import { RouterLink } from 'vue-router'

import { useRepositories } from '@/api/queries'
import PageHeader from '@/components/shell/PageHeader.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import AvatarStack from '@/components/ui/AvatarStack.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatCount } from '@/lib/format'
import { modelSummary } from '@/lib/series'
import { compareBy, useDateRange, useSort } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
const { start, end } = useDateRange()
const query = useRepositories({ slug, start, end })

const { key: sortKey, direction, toggle } = useSort('cost')

const COLUMNS = [
  { key: 'repo_key', label: 'Repository', numeric: false },
  { key: 'developers', label: 'Developers', numeric: false },
  { key: 'models', label: 'Models', numeric: false },
  { key: 'cost', label: 'Cost', numeric: true },
  { key: 'pull_requests', label: 'PRs', numeric: true },
  { key: 'sessions', label: 'Sessions', numeric: true },
  { key: 'output_tokens', label: 'Output', numeric: true },
  { key: 'cache_read_tokens', label: 'Cache read', numeric: true },
] as const

const rows = computed(() => {
  const source = query.data.value?.results ?? []
  const read = (row: (typeof source)[number]) => {
    switch (sortKey.value) {
      case 'repo_key':
        return row.repo_key
      case 'developers':
        return row.developer_count
      case 'models':
        return row.models.join(',')
      case 'pull_requests':
        return row.pull_requests
      case 'sessions':
        return row.sessions
      case 'output_tokens':
        return row.output_tokens.value
      case 'cache_read_tokens':
        return row.cache_read_tokens.value
      default:
        return row.cost.value
    }
  }
  return compareBy(source, read, direction.value)
})

/** A repository with no remote. The hook falls back to the root commit so the
 *  work still aggregates, but there is no name to show and no URL to link. */
function isRootCommit(repoKey: string): boolean {
  return repoKey.startsWith('rootcommit:')
}

function repoLabel(repoKey: string): string {
  if (!isRootCommit(repoKey)) return repoKey.replace(/^[^/]+\//, '')
  // Two checkouts with no remote are only distinguishable by their root
  // commit -- collapsing both to the same "no remote" label made unrelated
  // repositories look like a duplicate row for the same one.
  const hash = repoKey.slice('rootcommit:'.length, 'rootcommit:'.length + 7)
  return `Local repository (${hash})`
}
</script>

<template>
  <div>
    <PageHeader
      :org="name"
      title="Repositories"
      subtitle="Where agent spend goes, by repository — pull request or not."
    />

    <div class="flex flex-col gap-5 p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <AppPanel flush>
          <table class="w-full text-sm">
            <thead>
              <tr>
                <th
                  v-for="column in COLUMNS"
                  :key="column.key"
                  class="th"
                  :class="column.numeric ? 'text-right' : 'text-left'"
                >
                  <button class="sort" @click="toggle(column.key)">
                    {{ column.label }}
                    <span v-if="sortKey === column.key">{{
                      direction === 'asc' ? '↑' : '↓'
                    }}</span>
                  </button>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.repo_key" class="row">
                <td class="td">
                  <!-- A root-commit fallback is a checkout with no remote: no
                       identity to drill into, and nothing to link to. -->
                  <RouterLink
                    v-if="!isRootCommit(row.repo_key)"
                    :to="`/repositories/${row.repo_key}?org=${slug}`"
                    class="link text-strong"
                  >
                    {{ repoLabel(row.repo_key) }}
                  </RouterLink>
                  <span v-else class="text-muted italic">{{ repoLabel(row.repo_key) }}</span>
                </td>
                <td class="td">
                  <AvatarStack :people="row.developers" :total="row.developer_count" />
                </td>
                <td class="td text-muted">
                  {{ modelSummary(row.models) }}
                </td>
                <td class="td num text-strong"><MetricValue :metric="row.cost" /></td>
                <td class="td num">
                  <!-- Zero is an answer: work that never became a pull request.
                       Muting it keeps it readable without implying an error. -->
                  <span :class="row.pull_requests === 0 ? 'text-faint' : ''">
                    {{ formatCount(row.pull_requests) }}
                  </span>
                </td>
                <td class="td num">{{ formatCount(row.sessions) }}</td>
                <td class="td num text-muted"><MetricValue :metric="row.output_tokens" /></td>
                <td class="td num text-muted"><MetricValue :metric="row.cache_read_tokens" /></td>
              </tr>
            </tbody>
          </table>

          <p v-if="!rows.length" class="py-10 text-center text-sm text-muted">
            No agent activity against a repository in this range.
          </p>
        </AppPanel>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.th {
  padding: 10px 16px;
  font-weight: 500;
  color: rgb(var(--ink-muted-rgb));
  border-bottom: 1px solid rgb(var(--line-rgb));
  white-space: nowrap;
}
.td {
  padding: 9px 16px;
  border-bottom: 1px solid rgb(var(--line-rgb));
  white-space: nowrap;
}
.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.sort {
  cursor: pointer;
  background: none;
  border: 0;
  padding: 0;
  color: inherit;
  font: inherit;
}
.row:hover {
  background: rgb(var(--surface-raised-rgb));
}
</style>
