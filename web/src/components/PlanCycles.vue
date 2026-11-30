<script setup lang="ts">
/* Read-only vendor-cycle standing for every declared plan: not the calendar
 * month, the vendor's own billing cycle (backend/pricing/cycles.py). CRUD on
 * the underlying contract lives in VendorPlansPanel on the Settings page;
 * this is the "how is it tracking" view any member can see.
 *
 * Warnings render as amber text, never a red pill -- codeburn's wireframe
 * rule. A subscription running hot mid-cycle is not yet a failure state the
 * way an outage or a suppressed row is, and a red pill on every page a
 * developer glances at trains people to stop looking at red pills. */
import { computed } from 'vue'

import { useVendorPlanUsage } from '@/api/queries'
import type { VendorPlanUsage } from '@/api/types'
import MetricValue from '@/components/trust/MetricValue.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatDay, formatTimestamp, MIDDLE_DOT, parseDay, toIsoDay } from '@/lib/format'

const props = defineProps<{ slug: string }>()
const slug = computed(() => props.slug)

const query = useVendorPlanUsage(slug)
const plans = computed(() => query.data.value?.plans ?? [])

/** `cycle.end` is exclusive (pricing.cycles.cycle_bounds's [start, end)), so
 *  the display subtracts a day: "Aug 15 - Sep 14", not "Aug 15 - Sep 15". */
function cycleRange(start: string, end: string): string {
  const inclusiveEnd = parseDay(end)
  inclusiveEnd.setUTCDate(inclusiveEnd.getUTCDate() - 1)
  return `${formatDay(start)} – ${formatDay(toIsoDay(inclusiveEnd))}`
}

/** A visible amber note, not a status pill: on pace or behind it says
 *  nothing (silence is the normal case), and only a real overrun-in-progress
 *  earns the callout. */
function isRunningHot(plan: VendorPlanUsage): boolean {
  return Boolean(plan.pace && plan.pace.delta_fraction > 0.05)
}
</script>

<template>
  <StateBlock
    :status="query.status.value"
    :error="query.error.value"
    :empty="plans.length === 0"
    empty-title="No vendor plans configured"
    empty-detail="Add one under Settings to see its billing-cycle standing here."
  >
    <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
      <div v-for="plan in plans" :key="plan.id" class="tile">
        <div class="flex items-baseline justify-between gap-2">
          <p class="text-sm text-strong">{{ plan.label }}</p>
          <span class="text-xs text-faint">{{ plan.seats }} seats</span>
        </div>
        <p class="mt-1 text-xs text-faint">
          Cycle {{ cycleRange(plan.cycle.start, plan.cycle.end) }} {{ MIDDLE_DOT }} day
          {{ plan.cycle.day }} of {{ plan.cycle.days }}
        </p>

        <div class="mt-3 flex items-baseline justify-between">
          <span class="text-xs text-muted">Spend this cycle</span>
          <MetricValue :metric="plan.cycle_spend" compact />
        </div>
        <div class="mt-1 flex items-baseline justify-between">
          <span class="text-xs text-muted">Plan cost</span>
          <MetricValue :metric="plan.plan_cost" compact />
        </div>
        <div class="mt-1 flex items-baseline justify-between">
          <span class="text-xs text-muted">Projected cycle end</span>
          <MetricValue v-if="plan.projected" :metric="plan.projected" compact />
          <span v-else class="text-xs text-faint">not enough data yet</span>
        </div>

        <p v-if="isRunningHot(plan)" class="mt-2 text-xs text-warning">
          Running ahead of pace
          <template v-if="plan.pace?.exhausts_at">
            -- projected to pass the plan price around
            {{ formatTimestamp(plan.pace.exhausts_at) }}</template
          >.
        </p>
      </div>
    </div>
  </StateBlock>
</template>

<style scoped>
.tile {
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-lg);
  box-shadow: var(--elev-1);
}
</style>
