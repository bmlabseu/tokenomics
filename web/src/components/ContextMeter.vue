<script setup lang="ts">
/* How full the context window is, right now.
 *
 * `pressure_tokens` is the input side of the session's last request -- the
 * uncached input plus everything read and written from cache, per
 * `analytics.sessions._structured_panel` -- against `window`, the model's
 * advertised context size. Neither figure is a total across the session: a
 * session that ran ten turns at 20% full every time is a very different
 * story from one that ran ten turns climbing steadily to 100%, and this is
 * the meter for the second story, not the first. */
import { computed } from 'vue'

import type { SessionContext } from '@/api/types'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import { formatPercent, formatTokens } from '@/lib/format'

const props = defineProps<{ context: SessionContext }>()

const suppressed = computed(
  () => props.context.window.suppressed || props.context.pressure_tokens.suppressed,
)

const windowTokens = computed(() => props.context.window.value ?? 0)
const pressureTokens = computed(() => props.context.pressure_tokens.value ?? 0)

// A model reporting a zero-width window is a measurement gap, not a full
// meter -- capping the ratio at 100% keeps a rounding overshoot (the last
// request's cache reads can exceed a slightly stale window figure) from
// drawing a bar past its own track.
const ratio = computed(() => {
  if (!windowTokens.value) return null
  return Math.min(1, pressureTokens.value / windowTokens.value)
})

const pct = computed(() => (ratio.value === null ? null : ratio.value * 100))

// Same three-step escalation `CoverageBanner` uses for attribution: a bar that
// fades smoothly from calm to critical gives a reader no moment at which the
// number stopped being fine.
const level = computed<'ok' | 'warn' | 'critical'>(() => {
  if (pct.value === null) return 'ok'
  if (pct.value >= 90) return 'critical'
  if (pct.value >= 70) return 'warn'
  return 'ok'
})
</script>

<template>
  <div class="meter">
    <template v-if="suppressed">
      <SuppressedCell state="suppressed" />
    </template>
    <template v-else-if="pct === null">
      <SuppressedCell state="no-data" reason="This agent did not report a context window." />
    </template>
    <template v-else>
      <div
        class="track"
        role="meter"
        :aria-valuenow="Math.round(pct)"
        aria-valuemin="0"
        aria-valuemax="100"
      >
        <span class="fill" :class="`is-${level}`" :style="{ width: `${pct}%` }" />
      </div>
      <div class="labels">
        <span class="pct num" :class="`tone-${level}`">{{ formatPercent(pct, 1) }}</span>
        <span class="text-faint">
          {{ formatTokens(pressureTokens) }} of {{ formatTokens(windowTokens) }} tokens
        </span>
      </div>
    </template>
  </div>
</template>

<style scoped>
.meter {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.track {
  height: 10px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  overflow: hidden;
}

.fill {
  display: block;
  height: 100%;
  border-radius: var(--r-xs);
  transition: width 0.2s ease;
}

.fill.is-ok {
  background: var(--dir-good);
}
.fill.is-warn {
  background: var(--warning);
}
.fill.is-critical {
  background: var(--dir-bad);
}

.labels {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: var(--fs-sm);
}

.pct {
  font-weight: 500;
}
.tone-ok {
  color: var(--dir-good);
}
.tone-warn {
  color: var(--warning);
}
.tone-critical {
  color: var(--dir-bad);
}
</style>
