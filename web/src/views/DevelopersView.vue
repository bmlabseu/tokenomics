<script setup lang="ts">
/* Per-developer spend, or an honest statement that there is none to give.
 *
 * When the organisation's data policy is team-only the API returns
 * `granularity: 'team_only'` with an empty list. Rendering that as "no data"
 * would be a different and misleading claim, so the policy state gets its own
 * treatment and points at the view that does exist. */
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'

import { ApiError } from '@/api/client'
import { useDevelopers, useSetDeveloperReporting } from '@/api/queries'
import type { DeveloperRow } from '@/api/types'
import PageHeader from '@/components/shell/PageHeader.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import DeveloperAvatar from '@/components/ui/DeveloperAvatar.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import AppButton from '@/components/ui/AppButton.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { bucketDetail, bucketLabel, isReserved } from '@/lib/buckets'
import { formatCount } from '@/lib/format'
import { compareBy, useDateRange, useSort } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name, session } = useTenant()
const { start, end } = useDateRange()
const query = useDevelopers({ slug, start, end })

// Placing someone outside individual reporting is administering the product
// (`IsTenantAdmin`, same reasoning as identity confirm/unlink), so the action
// mirrors that gate here -- a rendering hint only, the backend decides for real.
const isAdmin = computed(() => session.role === 'owner' || session.role === 'admin')

const excludeReporting = useSetDeveloperReporting(slug)
const excludePending = ref<string | null>(null)
const excludeError = ref('')

// `developer_id` here is `tenants.Developer.pk` as a string -- ClickHouse
// carries nothing else about the person, and this endpoint's path segment is
// that same pk, so no separate lookup is needed to make the two agree.
function excludeFromReporting(row: DeveloperRow) {
  const developerId = Number(row.developer_id)
  if (!Number.isInteger(developerId)) return
  const label = row.user_email ?? row.developer_id
  // A person disappearing from every individual view an admin did not expect
  // has no undo button on this screen -- confirming here is cheaper than a
  // support ticket asking where someone went.
  if (
    !window.confirm(
      `Exclude ${label} from individual reporting? Their spend stays in aggregate totals but will no longer be named on this or any other individual view.`,
    )
  ) {
    return
  }
  excludeError.value = ''
  excludePending.value = row.developer_id
  excludeReporting.mutate(
    { developerId, excluded_from_reporting: true },
    {
      onError: (error) => {
        excludeError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not exclude that developer.')
            : 'Could not exclude that developer.'
      },
      onSettled: () => {
        excludePending.value = null
      },
    },
  )
}

const { key: sortKey, direction, toggle } = useSort('cost')

const COLUMNS = [
  { key: 'user_email', label: 'Developer', numeric: false },
  { key: 'team_id', label: 'Team', numeric: false },
  { key: 'cost', label: 'Cost', numeric: true },
  { key: 'sessions', label: 'Sessions', numeric: true },
  { key: 'requests', label: 'Requests', numeric: true },
  { key: 'input_tokens', label: 'Input', numeric: true },
  { key: 'output_tokens', label: 'Output', numeric: true },
  { key: 'cache_read_tokens', label: 'Cache read', numeric: true },
] as const

const suppressed = computed(() => query.data.value?.suppressed === true)

const rows = computed(() => {
  const source = query.data.value?.results ?? []
  const read = (row: (typeof source)[number]) => {
    switch (sortKey.value) {
      case 'user_email':
        return row.user_email ?? row.developer_id
      case 'team_id':
        return row.team_id ?? ''
      case 'sessions':
        return row.sessions
      case 'requests':
        return row.requests
      case 'input_tokens':
        return row.input_tokens.value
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

const teamsLink = computed(() => `/teams?org=${encodeURIComponent(slug.value)}`)
</script>

<template>
  <div>
    <PageHeader
      title="Developers"
      :org="name"
      subtitle="Spend by the person at the keyboard. Identity is inferred, never declared."
    />

    <div class="p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <!-- Policy, not absence. The distinction is the whole point. -->
        <AppPanel v-if="suppressed" title="Individual reporting is off">
          <div class="flex items-start gap-3">
            <SuppressedCell
              state="suppressed"
              :reason="
                query.data.value?.detail ?? 'Withheld by this organisation\'s data policy.'
              "
            />
            <div class="max-w-2xl">
              <p class="text-sm">
                {{ query.data.value?.detail }}
              </p>
              <p class="mt-2 text-sm text-muted">
                This is enforced where the numbers are computed, not here — rows for individual
                developers never leave the query engine, so there is nothing on this page to
                reveal.
              </p>
              <RouterLink :to="teamsLink" class="mt-3 inline-block text-sm link">
                See team rollups instead
              </RouterLink>
            </div>
          </div>
        </AppPanel>

        <AppPanel v-else flush>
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
                <th v-if="isAdmin" class="th text-left">
                  <!-- No sort: this column is an action, not a figure. -->
                  Reporting
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.developer_id" class="row">
                <td class="td">
                  <span v-if="row.user_email" class="flex items-center gap-2">
                    <DeveloperAvatar :src="row.avatar_url" :email="row.user_email" />
                    <span>{{ row.user_email }}</span>
                  </span>
                  <SuppressedCell
                    v-else
                    state="no-data"
                    reason="Telemetry arrived without an address we could resolve to a person."
                  />
                </td>
                <td class="td text-muted">
                  <span
                    v-if="row.team_id && isReserved(row.team_id)"
                    class="text-faint"
                    :title="bucketDetail(row.team_id)"
                  >
                    {{ bucketLabel(row.team_id) }}
                  </span>
                  <span v-else-if="row.team_id">{{ row.team_id }}</span>
                  <SuppressedCell v-else state="not-applicable" />
                </td>
                <td class="td num text-strong"><MetricValue :metric="row.cost" /></td>
                <td class="td num">{{ formatCount(row.sessions) }}</td>
                <td class="td num">{{ formatCount(row.requests) }}</td>
                <td class="td num text-muted"><MetricValue :metric="row.input_tokens" /></td>
                <td class="td num text-muted"><MetricValue :metric="row.output_tokens" /></td>
                <td class="td num text-muted"><MetricValue :metric="row.cache_read_tokens" /></td>
                <td v-if="isAdmin" class="td">
                  <!-- An excluded developer stops being returned by this query
                       entirely (invariant 11's `__unallocated__`/named-row
                       distinction, enforced in SQL) -- so this is a one-way
                       action, not a toggle: there is no "currently excluded"
                       state a still-visible row could ever be in. -->
                  <AppButton
                    class="row-action"
                    variant="ghost"
                    size="sm"
                    :loading="excludePending === row.developer_id"
                    @click="excludeFromReporting(row)"
                  >
                    Exclude
                  </AppButton>
                </td>
              </tr>
            </tbody>
          </table>

          <p v-if="!rows.length" class="py-10 text-center text-sm text-muted">
            No developer activity in this range.
          </p>
          <p v-if="excludeError" class="px-4 pb-4 text-sm text-critical" role="alert">
            {{ excludeError }}
          </p>
        </AppPanel>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
/* A destructive action on every row reads as a wall of red. It shows on the
 * row the pointer is on (or keyboard focus), and always on touch screens. */
@media (hover: hover) {
  .row-action {
    opacity: 0;
  }
  tr:hover .row-action,
  .row-action:focus-visible {
    opacity: 1;
  }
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

.link {
  color: var(--accent-quiet);
  text-decoration: underline;
  text-underline-offset: 2px;
}
</style>
