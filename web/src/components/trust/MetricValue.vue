<script setup lang="ts">
/* One metric envelope, rendered with both of its markings.
 *
 * `estimated` (~) and attribution (dotted underline) are orthogonal: a figure
 * can be exact-attribution and estimated-cost at once, and each marking must
 * survive without the other. */
import { computed } from 'vue'

import type { Metric } from '@/api/types'
import { readMetricAttribution } from '@/lib/attribution'
import {
  formatCount,
  formatDuration,
  formatPercent,
  formatTokens,
  formatUsd,
  formatUsdCompact,
  micros,
  type NullState,
} from '@/lib/format'

import SuppressedCell from './SuppressedCell.vue'

const props = withDefaults(
  defineProps<{
    metric: Metric
    compact?: boolean
    /** Show '$0.00' rather than falling back to the no-data glyph. */
    zeroIsMeasured?: boolean
  }>(),
  { compact: false, zeroIsMeasured: true },
)

const reading = computed(() => readMetricAttribution(props.metric))

const nullState = computed<NullState | null>(() => {
  if (props.metric.suppressed) return 'suppressed'
  if (props.metric.value === null) return 'no-data'
  if (props.metric.value === 0) return props.zeroIsMeasured ? null : 'no-data'
  return null
})

const text = computed(() => {
  const value = props.metric.value ?? 0
  if (props.metric.unit === 'usd_micros') {
    const amount = micros(value)
    return props.compact
      ? formatUsdCompact(amount, { estimated: props.metric.estimated })
      : formatUsd(amount, { estimated: props.metric.estimated })
  }
  if (props.metric.unit === 'tokens') return formatTokens(value)
  if (props.metric.unit === 'ms') return formatDuration(value)
  // Value arrives 0-1 (analytics.queries._ratio_metric); formatPercent wants
  // a 0-100 number, same convention as coverage's attributed_pct.
  if (props.metric.unit === 'ratio') return formatPercent(value * 100, 1)
  return formatCount(value)
})

const title = computed(() => {
  const parts: string[] = []
  if (props.metric.estimated) {
    parts.push('Estimated: derived from our dated pricing table, not a vendor invoice.')
  }
  if (reading.value.hasInferred) {
    parts.push('Contains cost placed by inference rather than an exact link.')
  }
  return parts.join(' ')
})
</script>

<template>
  <SuppressedCell v-if="nullState" :state="nullState" />
  <span v-else class="num" :class="{ 'marked-inferred': reading.hasInferred }" :title="title">
    {{ text }}
  </span>
</template>
