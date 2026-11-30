<script setup lang="ts">
/* The sessions behind a subject -- a repository/PR page filters by `repoKey`,
 * a developer page would filter by `developerId`. Self-contained (it runs its
 * own query) so either host just drops it into an `AppPanel` with the page's
 * existing date window.
 *
 * Suppression mirrors `SessionDetailView`: a session names exactly one
 * developer, so there is no aggregate to fall back to the way the other list
 * views do. `suppressed` means the shape is real but nobody's row survived
 * the caller's access -- not "no sessions in range", which is the ordinary
 * empty state `StateBlock` already renders. */
import { computed } from 'vue'
import { RouterLink } from 'vue-router'

import { useSessionList } from '@/api/queries'
import MetricValue from '@/components/trust/MetricValue.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp } from '@/lib/format'
import { modelSummary } from '@/lib/series'

const props = defineProps<{
  slug: string
  start: string
  end: string
  developerId?: string | null
  repoKey?: string | null
  /** Passed by the PR route on SubjectDetailView, not the repo route --
   *  which sessions were ever linked to this PR (session_pr_link), so its
   *  session list is narrower than "every session that touched the repo". */
  prNumber?: number | null
}>()

const query = useSessionList(
  {
    slug: computed(() => props.slug),
    start: computed(() => props.start),
    end: computed(() => props.end),
  },
  {
    developerId: computed(() => props.developerId),
    repoKey: computed(() => props.repoKey),
    prNumber: computed(() => props.prNumber),
  },
)

const data = computed(() => query.data.value)
const suppressed = computed(() => data.value?.suppressed === true)
const sessions = computed(() => data.value?.sessions ?? [])

function sessionLink(sessionId: string): string {
  return `/sessions/${encodeURIComponent(sessionId)}?org=${encodeURIComponent(props.slug)}`
}
</script>

<template>
  <StateBlock
    :status="query.status.value"
    :error="query.error.value"
    :empty="!suppressed && sessions.length === 0"
    empty-title="No sessions in this range"
  >
    <div v-if="suppressed" class="flex items-start gap-3 p-4">
      <SuppressedCell
        state="suppressed"
        reason="These sessions belong to a developer this organisation's data policy does not let you name."
      />
      <p class="max-w-2xl text-sm text-muted">
        This organisation reports team-level rollups only, and these sessions are not your own.
      </p>
    </div>

    <table v-else class="w-full text-sm">
      <thead>
        <tr>
          <th class="th text-left">Session</th>
          <th class="th text-left">Tool</th>
          <th class="th text-left">Models</th>
          <th class="th text-left">Started</th>
          <th class="th text-left">Ended</th>
          <th class="th text-right">Requests</th>
          <th class="th text-right">Tokens</th>
          <th class="th text-right">Cost</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in sessions" :key="row.session_id" class="row">
          <td class="td text-strong">
            <RouterLink :to="sessionLink(row.session_id)" class="link">
              {{ row.session_id }}
            </RouterLink>
          </td>
          <td class="td text-muted">{{ row.tool }}</td>
          <td class="td text-muted">{{ modelSummary(row.models) }}</td>
          <td class="td text-muted">{{ formatTimestamp(row.started_at) }}</td>
          <td class="td text-muted">{{ formatTimestamp(row.ended_at) }}</td>
          <td class="td num"><MetricValue :metric="row.requests" /></td>
          <td class="td num"><MetricValue :metric="row.tokens_total" /></td>
          <td class="td num"><MetricValue :metric="row.cost_usd_derived_micros" /></td>
        </tr>
      </tbody>
    </table>
  </StateBlock>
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
.row:hover {
  background: rgb(var(--surface-raised-rgb));
}
.link {
  color: var(--accent-quiet);
  text-decoration: underline;
  text-underline-offset: 2px;
}
</style>
