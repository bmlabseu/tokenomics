<script setup lang="ts">
/* The headline table: cost per pull request, with what placed it there.
 *
 * Coverage travels in the same response for a reason -- a per-PR breakdown
 * covering 60% of spend is misleading unless the other 40% is in the same
 * frame -- so the banner is not optional chrome here. */
import { computed } from 'vue'

import { usePullRequests } from '@/api/queries'
import PageHeader from '@/components/shell/PageHeader.vue'
import AttributionChip from '@/components/trust/AttributionChip.vue'
import CoverageBanner from '@/components/trust/CoverageBanner.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatCount, formatTimestamp, shortRepo } from '@/lib/format'
import { compareBy, useNumberParam, useQueryParam, useSort } from '@/lib/urlState'
import { useDateRange } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
const { start, end } = useDateRange()

// The page lives in the URL so a shared link opens on the same page of results.
const offset = useNumberParam('offset', 0)
const query = usePullRequests({ slug, start, end }, offset)

const repoFilter = useQueryParam('repo', '')
const { key: sortKey, direction, toggle } = useSort('cost')

const page = computed(() => query.data.value)
const limit = computed(() => page.value?.limit ?? 0)
const total = computed(() => page.value?.total ?? 0)
const hasMore = computed(
  () => total.value > (page.value?.offset ?? 0) + (page.value?.results.length ?? 0),
)
const canGoBack = computed(() => offset.value > 0)

const rangeLabel = computed(() => {
  if (!page.value) return ''
  const first = page.value.offset + 1
  const last = page.value.offset + page.value.results.length
  return `${formatCount(first)}–${formatCount(last)} of ${formatCount(total.value)}`
})

const COLUMNS = [
  { key: 'pr_number', label: 'Pull request', numeric: false },
  { key: 'repo_key', label: 'Repository', numeric: false },
  { key: 'ai', label: 'AI', numeric: false },
  { key: 'cost', label: 'Cost', numeric: true },
  { key: 'attribution', label: 'Attribution', numeric: false },
  { key: 'developers', label: 'Devs', numeric: true },
  { key: 'sessions', label: 'Sessions', numeric: true },
  { key: 'tokens', label: 'Tokens', numeric: true },
  { key: 'last_activity', label: 'Last activity', numeric: true },
] as const

const repos = computed(() => {
  const seen = new Set((query.data.value?.results ?? []).map((row) => row.repo_key))
  return [...seen].sort()
})

const rows = computed(() => {
  const source = (query.data.value?.results ?? []).filter(
    (row) => !repoFilter.value || row.repo_key === repoFilter.value,
  )

  const read = (row: (typeof source)[number]) => {
    switch (sortKey.value) {
      case 'pr_number':
        return row.pr_number
      case 'repo_key':
        return row.repo_key
      case 'ai':
        return row.ai.used ? 1 : 0
      case 'developers':
        return row.developers
      case 'sessions':
        return row.sessions
      case 'tokens':
        return (row.input_tokens.value ?? 0) + (row.output_tokens.value ?? 0)
      case 'last_activity':
        return row.last_activity ? Date.parse(row.last_activity) : null
      default:
        return row.cost.value
    }
  }
  return compareBy(source, read, direction.value)
})

/** Only produces a link for a host we recognise. A wrong deep link into
 *  someone's VCS is worse than no link. */
function prUrl(repoKey: string, number: number): string | null {
  if (/^github\.com\//.test(repoKey)) return `https://${repoKey}/pull/${number}`
  if (/^gitlab\.com\//.test(repoKey)) return `https://${repoKey}/-/merge_requests/${number}`
  if (/^bitbucket\.org\//.test(repoKey)) return `https://${repoKey}/pull-requests/${number}`
  return null
}
</script>

<template>
  <div>
    <PageHeader
      title="Pull requests"
      :org="name"
      subtitle="Every pull request in a connected repository, and what agent work went into it."
    />

    <div class="flex flex-col gap-5 p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <template v-if="query.data.value">
          <CoverageBanner :coverage="page!.coverage" :attributable="total > 0" />

          <AppPanel class="mt-5" flush>
            <template #actions>
              <select v-model="repoFilter" class="filter" aria-label="Filter by repository">
                <option value="">All repositories</option>
                <option v-for="repo in repos" :key="repo" :value="repo">
                  {{ shortRepo(repo) }}
                </option>
              </select>
            </template>

            <table class="w-full">
              <thead>
                <tr>
                  <th
                    v-for="column in COLUMNS"
                    :key="column.key"
                    class="th"
                    :class="column.numeric ? 'num' : 'text-left'"
                    :aria-sort="
                      sortKey === column.key
                        ? direction === 'asc'
                          ? 'ascending'
                          : 'descending'
                        : 'none'
                    "
                  >
                    <button
                      v-if="column.key !== 'attribution'"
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
                <tr v-for="row in rows" :key="`${row.repo_key}#${row.pr_number}`" class="row">
                  <td class="td">
                    <a
                      v-if="prUrl(row.repo_key, row.pr_number)"
                      :href="prUrl(row.repo_key, row.pr_number)!"
                      class="mono link"
                      target="_blank"
                      rel="noreferrer noopener"
                    >
                      #{{ row.pr_number }}
                    </a>
                    <span v-else class="mono">#{{ row.pr_number }}</span>
                    <RouterLink
                      v-if="row.title"
                      :to="`/pull-requests/${row.pr_number}/${row.repo_key}?org=${slug}`"
                      class="ml-2 text-xs link"
                      >{{ row.title }}</RouterLink
                    >
                    <span v-if="row.branch" class="branch">{{ row.branch }}</span>
                  </td>
                  <td class="td text-muted">{{ shortRepo(row.repo_key) }}</td>
                  <td class="td">
                    <span v-if="row.ai.used" class="ai-yes" :title="row.ai.labels.join(' · ')">
                      {{ row.ai.signals.includes('attributed_cost') ? 'Measured' : 'Marker' }}
                    </span>
                    <span v-else class="ai-no" title="No agent cost and no commit marker.">
                      None
                    </span>
                  </td>
                  <td class="td num text-strong">
                    <MetricValue :metric="row.cost" />
                  </td>
                  <td class="td">
                    <!-- Confidence grades a measurement. With no cost on the PR
                         there is nothing to grade, and an 'unattributed' chip
                         would read as a failed attribution rather than as an
                         agent that never touched it. -->
                    <AttributionChip
                      v-if="row.cost.value !== null"
                      :attribution="row.cost.attribution"
                    />
                    <SuppressedCell
                      v-else-if="row.cost.suppressed"
                      state="suppressed"
                      reason="Too few developers on this pull request to report."
                    />
                    <span v-else class="text-faint">—</span>
                  </td>
                  <td class="td num">{{ formatCount(row.developers) }}</td>
                  <td class="td num">{{ formatCount(row.sessions) }}</td>
                  <td class="td num text-muted">
                    <MetricValue
                      :metric="{
                        value: (row.input_tokens.value ?? 0) + (row.output_tokens.value ?? 0),
                        unit: 'tokens',
                        attribution: {},
                        estimated: false,
                        suppressed: row.input_tokens.suppressed,
                      }"
                    />
                  </td>
                  <td class="td num text-muted">
                    <SuppressedCell
                      v-if="!row.last_activity"
                      state="no-data"
                      reason="No activity timestamp on this pull request in the selected range."
                    />
                    <span v-else>{{ formatTimestamp(row.last_activity) }}</span>
                  </td>
                </tr>
              </tbody>
            </table>

            <p v-if="!rows.length" class="py-10 text-center text-sm text-muted">
              No pull requests in this range
              <template v-if="repoFilter"> for {{ shortRepo(repoFilter) }}</template
              >.
            </p>

            <div v-if="total > 0" class="flex items-center justify-between px-4 py-2">
              <span class="text-xs text-faint">{{ rangeLabel }}</span>
              <div class="flex items-center gap-2">
                <button
                  type="button"
                  class="page-btn"
                  :disabled="!canGoBack"
                  @click="offset = Math.max(0, offset - limit)"
                >
                  Previous
                </button>
                <button
                  type="button"
                  class="page-btn"
                  :disabled="!hasMore"
                  @click="offset = offset + limit"
                >
                  Next
                </button>
              </div>
            </div>
          </AppPanel>

          <p class="text-xs text-faint">
            Three filled bars is an exact link; two is a branch inference; one is a time overlap.
            Confidence is not quality — an inferred figure is the honest output of a ladder that
            ran out of evidence, not a broken one.
          </p>
        </template>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
/* 'None' is an answer, not an absence, so it is muted rather than hidden --
 * a blank cell here reads as missing data. */
.ai-yes {
  font-size: 12px;
  color: rgb(var(--ink-strong-rgb));
}
.ai-no {
  font-size: 12px;
  color: rgb(var(--ink-faint-rgb));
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

/* Under the title rather than beside it: inline, the branch made the first
 * column wide enough to push the last one out of a 1280px window. */
.branch {
  display: block;
  margin-top: 1px;
  color: var(--ink-faint);
  font-size: var(--fs-xs);
}

.td {
  height: var(--row-h);
  padding: 6px 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.55);
  font-size: var(--fs-base);
  white-space: nowrap;
}

.filter {
  height: 26px;
  padding: 0 7px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
}

.page-btn {
  height: var(--control-h);
  padding: 0 10px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-base);
}
.page-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.page-btn:not(:disabled):hover {
  background: var(--surface-raised);
  color: var(--ink-strong);
}

.link {
  color: var(--accent-quiet);
}
.link:hover {
  text-decoration: underline;
}
</style>
