<script setup lang="ts">
/* One row per step, or -- for an agent that reports no turn/step at all
 * (`analytics.sessions._flat_panel`, every entry pinned to turn 0 / step 0) --
 * one row per request instead. The two shapes share a table because the
 * columns that matter (model, LLM time, tool calls, tokens) mean the same
 * thing either way; only the leftmost column's label changes. */
import { computed } from 'vue'

import type { SessionTimelineEntry } from '@/api/types'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatDuration, formatTimestamp, formatTokens } from '@/lib/format'
import { shortModel } from '@/lib/series'

const props = defineProps<{ timeline: SessionTimelineEntry[] }>()

// Real turn/step numbering starts at 1 (see `_structured_panel`'s GROUP BY),
// so every entry sitting at (0, 0) is the flat-agent signature, not
// coincidence.
const isFlat = computed(
  () => props.timeline.length > 0 && props.timeline.every((entry) => entry.turn === 0),
)

function entryTokens(entry: SessionTimelineEntry): number {
  return Object.values(entry.tokens).reduce((sum, value) => sum + value, 0)
}
</script>

<template>
  <StateBlock
    status="success"
    :empty="!timeline.length"
    empty-title="No steps recorded"
    empty-detail="This session has no timeline data yet."
  >
    <div class="overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr>
            <th class="th text-left">{{ isFlat ? 'Request' : 'Turn.Step' }}</th>
            <th class="th text-left">Model</th>
            <th class="th text-left">When</th>
            <th class="th text-right">LLM time</th>
            <th class="th text-right">TTFT</th>
            <th class="th text-left">Tool calls</th>
            <th class="th text-right">Tokens</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="(entry, index) in timeline"
            :key="`${entry.turn}-${entry.step}-${index}`"
            class="row"
          >
            <td class="td text-strong num">
              {{ isFlat ? index + 1 : `${entry.turn}.${entry.step}` }}
            </td>
            <td class="td text-muted">
              {{ entry.model ? shortModel(entry.model) : '—' }}
            </td>
            <td class="td text-faint">{{ formatTimestamp(entry.ts) }}</td>
            <td class="td num">{{ formatDuration(entry.llm_ms) }}</td>
            <td class="td num text-muted">
              {{ entry.ttft_ms !== undefined ? formatDuration(entry.ttft_ms) : '—' }}
            </td>
            <td class="td">
              <span v-if="!entry.tool_calls.length" class="text-faint">—</span>
              <span v-else class="flex flex-wrap gap-1.5">
                <span
                  v-for="(call, callIndex) in entry.tool_calls"
                  :key="callIndex"
                  class="pill"
                  :class="call.success ? 'pill-ok' : 'pill-fail'"
                  :title="`${call.name}: ${formatDuration(call.tool_ms)}, ${call.success ? 'succeeded' : 'failed'}`"
                >
                  {{ call.name }}
                  <span class="text-faint">{{ formatDuration(call.tool_ms) }}</span>
                </span>
              </span>
            </td>
            <td class="td num text-muted">{{ formatTokens(entryTokens(entry)) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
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

.pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: var(--fs-xs);
  border: 1px solid rgb(var(--line-rgb));
  background: var(--surface-inset);
}
.pill-fail {
  border-color: rgb(var(--severe-rgb) / 0.5);
  color: var(--severe);
}
</style>
