<script setup lang="ts">
/* The five null-ish states, kept apart.
 *
 *   zero            a measured 0        $0.00
 *   no-data         nothing arrived     —
 *   not-applicable  the question is wrong for this row   ·
 *   suppressed      withheld by policy  ⊘ on an inset well
 *   unattributed    measured, unplaced  the number, dotted-underlined
 *
 * Conflating any two turns a deliberate decision into what reads as a bug. The
 * suppressed glyph in particular sits on an inset background so it reads as a
 * closed door rather than a cell that failed to render. */
import { computed } from 'vue'

import { CIRCLED_SLASH, EM_DASH, MIDDLE_DOT, type NullState } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    state: NullState
    /** Overrides the default explanation, e.g. the API's `detail` string. */
    reason?: string
    /** For `zero` and `unattributed`, the value to print. */
    value?: string
    minGroupSize?: number
  }>(),
  { reason: '', value: '' },
)

const DEFAULT_REASON: Record<NullState, string> = {
  zero: 'Measured, and it was zero.',
  'no-data': 'No measurement for this row in the selected range.',
  'not-applicable': 'This measure does not apply to this row.',
  suppressed: 'Withheld: the group is too small to report without identifying an individual.',
  unattributed: 'Measured, but no link places it on a pull request.',
}

const label = computed(() => props.reason || DEFAULT_REASON[props.state])

const suppressedLabel = computed(() =>
  props.minGroupSize
    ? `${label.value} This organisation reports groups of ${props.minGroupSize} or more.`
    : label.value,
)
</script>

<template>
  <span v-if="state === 'suppressed'" class="well" :title="suppressedLabel">
    <span aria-hidden="true">{{ CIRCLED_SLASH }}</span>
    <span class="sr-only">Suppressed</span>
  </span>

  <span
    v-else-if="state === 'unattributed'"
    class="marked-unattributed text-muted"
    :title="label"
  >
    {{ value || EM_DASH }}
    <span class="sr-only">unattributed</span>
  </span>

  <span v-else-if="state === 'no-data'" class="text-faint" :title="label">
    <span aria-hidden="true">{{ EM_DASH }}</span>
    <span class="sr-only">No data</span>
  </span>

  <span v-else-if="state === 'not-applicable'" class="text-faint" :title="label">
    <span aria-hidden="true">{{ MIDDLE_DOT }}</span>
    <span class="sr-only">Not applicable</span>
  </span>

  <span v-else class="text-muted" :title="label">{{ value || '0' }}</span>
</template>

<style scoped>
.well {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 18px;
  padding: 0 5px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px rgb(var(--line-rgb) / 0.9);
  /* Muted, not faint: on the light inset well `--ink-faint` lands around 2.5:1,
   * and a glyph nobody can read is indistinguishable from an empty cell. */
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  line-height: 1;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border-width: 0;
}
</style>
