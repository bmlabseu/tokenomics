<script setup lang="ts">
/* Three bars. The filled count is the rung: 3 exact, 2 branch-inferred,
 * 1 overlap-inferred, 0 unattributed (outlined and dashed).
 *
 * Confidence is not quality. Colouring `exact` green would say inferred spend
 * is a failure, and it is not -- it is the honest output of a ladder that runs
 * out of evidence. So the rungs differ by saturation on one neutral hue, and
 * the count carries the meaning for anyone who cannot see the difference. */
import { computed } from 'vue'

import type { AttributionRung } from '@/api/types'
import { RUNG_BARS, RUNG_DETAIL, RUNG_LABEL, RUNGS, readAttribution } from '@/lib/attribution'
import { formatShare, formatUsd } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    rung?: AttributionRung
    /** Micros per rung. When given, the dominant rung and the tooltip
     *  breakdown are both derived from it. */
    attribution?: Partial<Record<AttributionRung, number>>
    /** Render the rung name next to the bars. Off in dense tables. */
    showLabel?: boolean
  }>(),
  { showLabel: false },
)

const reading = computed(() => readAttribution(props.attribution))
const rung = computed<AttributionRung>(() => props.rung ?? reading.value.rung)
const filled = computed(() => RUNG_BARS[rung.value])

const rows = computed(() =>
  RUNGS.filter((name) => reading.value.breakdown[name] > 0).map((name) => ({
    name,
    label: RUNG_LABEL[name],
    cost: formatUsd(reading.value.breakdown[name], { estimated: true }),
    share: formatShare(reading.value.breakdown[name], reading.value.total),
  })),
)

const title = computed(() => {
  const head = `${RUNG_LABEL[rung.value]} — ${RUNG_DETAIL[rung.value]}`
  if (!rows.value.length) return head
  const detail = rows.value.map((row) => `${row.label}: ${row.cost} (${row.share})`).join('\n')
  return `${head}\n\n${detail}`
})
</script>

<template>
  <span
    class="inline-flex items-center gap-[5px] align-middle"
    :title="title"
    role="img"
    :aria-label="`Attribution: ${RUNG_LABEL[rung]}${reading.mixed ? ', mixed' : ''}`"
  >
    <span class="flex items-end gap-[2px]" aria-hidden="true">
      <span
        v-for="index in 3"
        :key="index"
        class="block h-[10px] w-[3px] rounded-[1px]"
        :class="[index <= filled ? `bar-${rung}` : 'bar-empty', filled === 0 ? 'bar-none' : '']"
      />
    </span>
    <span v-if="showLabel" class="text-xs text-muted">
      {{ RUNG_LABEL[rung] }}<template v-if="reading.mixed"> · mixed</template>
    </span>
  </span>
</template>

<style scoped>
/* One hue, three saturations. Not a red-amber-green ramp. */
.bar-exact {
  background: rgb(var(--ink-strong-rgb));
}
.bar-inferred_strong {
  background: rgb(var(--ink-muted-rgb));
}
.bar-inferred_weak {
  background: rgb(var(--ink-faint-rgb));
}

.bar-empty {
  background: transparent;
  box-shadow: inset 0 0 0 1px rgb(var(--line-strong-rgb));
}

/* Zero filled bars would otherwise be indistinguishable from a component that
 * failed to load, so the empty state is drawn deliberately. */
.bar-none {
  border: 1px dashed rgb(var(--severe-rgb) / 0.8);
  box-shadow: none;
  width: 3px;
}
</style>
