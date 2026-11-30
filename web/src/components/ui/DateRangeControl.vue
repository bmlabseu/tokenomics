<script setup lang="ts">
/* The date range, held in the query string.
 *
 * Presets write absolute dates rather than a `range=30d` token: '30 days' means
 * a different window tomorrow, and a link someone pasted into a thread has to
 * still show the numbers they were arguing about. */
import { RANGE_PRESETS, useDateRange } from '@/lib/urlState'

const { start, end, setPreset, activePreset } = useDateRange()
</script>

<template>
  <div class="flex flex-wrap items-center gap-2">
    <div class="segmented" role="group" aria-label="Date range preset">
      <button
        v-for="preset in RANGE_PRESETS"
        :key="preset.id"
        type="button"
        :aria-pressed="activePreset === preset.id"
        :class="{ active: activePreset === preset.id }"
        @click="setPreset(preset.days)"
      >
        {{ preset.label }}
      </button>
    </div>

    <div class="flex items-center gap-1.5 text-sm text-muted">
      <input v-model="start" type="date" class="date" aria-label="Start date" :max="end" />
      <span aria-hidden="true">→</span>
      <input v-model="end" type="date" class="date" aria-label="End date" :min="start" />
    </div>
  </div>
</template>

<style scoped>
.segmented {
  display: inline-flex;
  padding: 2px;
  border-radius: var(--r-md);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
}

.segmented button {
  height: 24px;
  padding: 0 9px;
  border-radius: var(--r-sm);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  font-weight: 500;
}
.segmented button:hover {
  color: var(--ink-strong);
}
.segmented button.active {
  background: var(--surface);
  color: var(--ink-strong);
  box-shadow: 0 0 0 1px var(--line-strong);
}

.date {
  height: var(--control-h);
  padding: 0 8px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
  font-variant-numeric: tabular-nums;
}
</style>
