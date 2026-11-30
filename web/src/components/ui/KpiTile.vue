<script setup lang="ts">
/* One headline figure, with its markings and (when there is a baseline) its
 * change. The arrow always points at the numeric change; only the colour
 * encodes whether that change is good, and that comes from `betterDirection`. */
import { computed } from 'vue'

import type { Metric } from '@/api/types'
import { delta, type BetterDirection } from '@/lib/format'

import MetricValue from '../trust/MetricValue.vue'

const props = withDefaults(
  defineProps<{
    label: string
    metric: Metric
    /** Same metric over the preceding window of equal length. */
    baseline?: number | null
    betterDirection?: BetterDirection
    hint?: string
  }>(),
  { baseline: null, betterDirection: 'neutral' },
)

const change = computed(() =>
  props.baseline === null || props.metric.value === null
    ? null
    : delta(props.metric.value, props.baseline, props.betterDirection),
)
</script>

<template>
  <div class="tile">
    <p class="text-sm text-muted" :title="hint">{{ label }}</p>
    <p class="figure mt-2 text-2xl leading-none text-strong tnum">
      <MetricValue :metric="metric" />
    </p>
    <p
      v-if="change"
      class="mt-2 flex items-baseline gap-1 text-sm"
      :class="`tone-${change.tone}`"
    >
      <span aria-hidden="true">{{ change.arrow }}</span>
      <span class="num">{{ change.text }}</span>
      <span class="text-faint">vs previous period</span>
    </p>
  </div>
</template>

<style scoped>
.tile {
  padding: 16px 18px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-lg);
  box-shadow: var(--elev-1);
}

.figure {
  font-family: var(--ff-display);
  font-weight: 500;
  letter-spacing: -0.02em;
}

.tone-good {
  color: var(--dir-good);
}
.tone-bad {
  color: var(--dir-bad);
}
.tone-flat {
  color: var(--dir-flat);
}
</style>
