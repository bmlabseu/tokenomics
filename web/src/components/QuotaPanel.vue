<script setup lang="ts">
/* How close each vendor login on the fleet is to its own rate-limit window --
 * a signal no OTLP export carries (`agent/readers/quota_probe.py`'s own
 * docstring). Self-contained, like every other panel on this page: it runs
 * its own query rather than taking data as a prop.
 *
 * `used`/`limit` are native to the provider (docs/local-readers.md,
 * `clickhouse/migrations/0029_quota_snapshot.sql`): percentage points
 * (0-100, limit.value === 100) for every rate-limited window, raw
 * balance/allowance units for `credits`. Never normalised here either -- the
 * progress fraction is computed once, the same way `backend/quota/pace.py`
 * computes `used_fraction`, and the raw figures still render through
 * `MetricValue` untouched.
 *
 * Pace renders as amber text, never a red pill -- the same call PlanCycles
 * makes for a vendor-plan cycle running hot: an account burning ahead of a
 * flat-rate projection is not yet a failure state, and training a developer
 * to flinch at a red pill on a page they glance at constantly teaches them to
 * stop looking. */
import { computed } from 'vue'
import { RouterLink } from 'vue-router'

import { useQuota } from '@/api/queries'
import type { QuotaSnapshot } from '@/api/types'
import MetricValue from '@/components/trust/MetricValue.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatPercent, formatTimestamp } from '@/lib/format'

const props = defineProps<{ slug: string }>()
const slug = computed(() => props.slug)

const query = useQuota(slug)
const snapshots = computed(() => query.data.value?.snapshots ?? [])

const WINDOW_LABEL: Record<string, string> = {
  five_hour: '5 hour',
  weekly: 'Weekly',
  monthly: 'Monthly',
  credits: 'Credits',
}

interface ProviderGroup {
  provider: string
  windows: QuotaSnapshot[]
}

// Providers in the order the backend already returns them (`ORDER BY
// provider, window_kind` in `quota.queries._LATEST_SQL`), just regrouped for
// a per-provider card rather than a flat list.
const groups = computed<ProviderGroup[]>(() => {
  const byProvider = new Map<string, QuotaSnapshot[]>()
  for (const snapshot of snapshots.value) {
    const list = byProvider.get(snapshot.provider) ?? []
    list.push(snapshot)
    byProvider.set(snapshot.provider, list)
  }
  return [...byProvider.entries()].map(([provider, windows]) => ({ provider, windows }))
})

/** Null when the window has no ceiling to measure against (an uncapped
 *  credits balance) -- no bar, rather than a fabricated full or empty one. */
function fraction(snapshot: QuotaSnapshot): number | null {
  const used = snapshot.used.value
  const limit = snapshot.limit.value
  if (used === null || limit === null || limit <= 0) return null
  return Math.min(1, Math.max(0, used / limit))
}

/** For a rate-limited window `limit.value` is always 100 (percentage
 *  points), so showing it alongside `used` would just repeat "of 100%" on
 *  every row; `credits` has a real, sometimes-absent ceiling worth naming. */
function showsLimit(snapshot: QuotaSnapshot): boolean {
  return snapshot.used.unit !== 'percent' && snapshot.limit.value !== null
}

/** Same 5-point threshold PlanCycles uses for a vendor plan's pace: on or
 *  under budget says nothing, and only a real overrun-in-progress earns the
 *  callout. */
function isRunningHot(snapshot: QuotaSnapshot): boolean {
  return Boolean(snapshot.pace && snapshot.pace.delta_fraction > 0.05)
}
</script>

<template>
  <StateBlock
    :status="query.status.value"
    :error="query.error.value"
    :empty="groups.length === 0"
    empty-title="No quota data yet"
    empty-detail="Quota appears here once a developer's machine has synced its usage at least once. It is a best-effort read of each vendor's own rate-limit standing, so coverage varies by provider."
  >
    <template #empty-actions>
      <RouterLink to="/setup" class="mt-3 inline-block link">Set up agent tracking</RouterLink>
    </template>
    <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
      <AppPanel v-for="group in groups" :key="group.provider" :title="group.provider">
        <div class="flex flex-col gap-3">
          <div v-for="snapshot in group.windows" :key="snapshot.window_kind" class="window-row">
            <div class="flex items-baseline justify-between gap-2">
              <span class="text-sm text-strong">
                {{ WINDOW_LABEL[snapshot.window_kind] ?? snapshot.window_kind }}
              </span>
              <span class="num text-sm text-muted">
                <MetricValue :metric="snapshot.used" compact /><template
                  v-if="snapshot.used.unit === 'percent'"
                  >%</template
                >
                <template v-if="showsLimit(snapshot)">
                  / <MetricValue :metric="snapshot.limit" compact /> credits</template
                >
                <template v-else-if="snapshot.used.unit === 'credits'"> credits, no cap</template>
              </span>
            </div>

            <div v-if="fraction(snapshot) !== null" class="track">
              <span class="fill" :style="{ width: `${(fraction(snapshot) ?? 0) * 100}%` }" />
            </div>

            <p class="mt-1 text-xs text-faint">
              <span v-if="snapshot.resets_at"
                >Resets {{ formatTimestamp(snapshot.resets_at) }}</span
              >
              <span v-else>No reset time reported</span>
            </p>

            <p v-if="isRunningHot(snapshot)" class="mt-1 text-xs text-warning">
              Running ahead of pace
              <template v-if="snapshot.pace?.expected_fraction !== undefined">
                -- expected {{ formatPercent((snapshot.pace?.expected_fraction ?? 0) * 100, 0) }},
                projecting
                {{ formatPercent((snapshot.pace?.projected_at_reset ?? 0) * 100, 0) }} by
                reset</template
              >.
              <template v-if="snapshot.pace?.exhausts_at">
                Projected to exhaust around
                {{ formatTimestamp(snapshot.pace.exhausts_at) }}.</template
              >
            </p>
          </div>
        </div>
      </AppPanel>
    </div>
  </StateBlock>
</template>

<style scoped>
.window-row + .window-row {
  padding-top: 12px;
  border-top: 1px solid rgb(var(--line-rgb) / 0.55);
}

.track {
  margin-top: 6px;
  height: 6px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  overflow: hidden;
}

.fill {
  display: block;
  height: 100%;
  border-radius: var(--r-xs);
  background: var(--accent);
}

.link {
  color: var(--accent-quiet);
}
.link:hover {
  text-decoration: underline;
}
</style>
