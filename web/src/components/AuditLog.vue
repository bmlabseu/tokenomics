<script setup lang="ts">
/* Every privileged action, newest first -- the substrate for "who changed X,
 * and when" a DPA or works council eventually asks.
 *
 * Self-contained, like SessionList: it runs its own query so `SettingsView`
 * just drops it into a panel. The host still decides *whether* to mount it --
 * the endpoint 404s for anyone below admin, and there is no reason to fire a
 * request a plain member's role will never let through. */
import { computed, ref, watch } from 'vue'

import { useAuditLog } from '@/api/queries'
import type { AuditEvent } from '@/api/types'
import FeatureGate from '@/components/FeatureGate.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp } from '@/lib/format'

const props = defineProps<{ slug: string }>()

const PAGE_SIZE = 50

// A keyset cursor, not an offset: a row landing between two loads must not
// shift what "the next page" means. Resetting it to null (below) starts the
// walk over, which is the only time the accumulated list below is replaced
// rather than appended to.
const before = ref<number | null>(null)
const rows = ref<AuditEvent[]>([])

const query = useAuditLog(
  computed(() => props.slug),
  { limit: PAGE_SIZE, before },
)

watch(
  () => query.data.value,
  (page) => {
    if (!page) return
    rows.value = before.value === null ? page.events : [...rows.value, ...page.events]
  },
  // A cache hit resolves synchronously, before the watcher would otherwise
  // fire on a later change -- without this the table stays empty on a page
  // TanStack Query already had cached.
  { immediate: true },
)

const nextBefore = computed(() => query.data.value?.next_before ?? null)

function loadOlder() {
  if (nextBefore.value !== null) before.value = nextBefore.value
}

/** Every field either side of the change named, so an addition (`before`
 *  null) and a removal (`after` null) render as one-sided rather than a diff
 *  against nothing. Values are scalars only -- the backend never sends
 *  anything else -- and a masked one already arrives as the literal `***`. */
function diff(event: AuditEvent): { key: string; from: unknown; to: unknown }[] {
  const keys = new Set([...Object.keys(event.before ?? {}), ...Object.keys(event.after ?? {})])
  return [...keys].sort().map((key) => ({
    key,
    from: event.before?.[key],
    to: event.after?.[key],
  }))
}

function cell(value: unknown): string {
  if (value === undefined) return ''
  return value === null ? 'null' : String(value)
}
</script>

<template>
  <StateBlock
    :status="query.status.value"
    :error="query.error.value"
    :empty="rows.length === 0"
    empty-title="No privileged actions recorded yet"
    empty-detail="Every policy change, invitation, key rotation and identity edit will show up
      here as soon as one happens."
  >
    <table class="w-full text-sm">
      <thead>
        <tr class="text-left text-muted">
          <th class="th">When</th>
          <th class="th">Who</th>
          <th class="th">Action</th>
          <th class="th">Target</th>
          <th class="th">Change</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="event in rows" :key="event.id" class="row">
          <td class="td text-faint">{{ formatTimestamp(event.created_at) }}</td>
          <td class="td">{{ event.actor }}</td>
          <td class="td mono">{{ event.action }}</td>
          <td class="td text-muted">
            {{ event.target_type }}{{ event.target_id ? ` #${event.target_id}` : '' }}
          </td>
          <td class="td">
            <span v-for="pair in diff(event)" :key="pair.key" class="diff-pair">
              <span class="text-faint">{{ pair.key }}:</span>
              <template v-if="pair.from !== undefined && pair.to !== undefined">
                {{ cell(pair.from) }} → {{ cell(pair.to) }}
              </template>
              <template v-else>{{ cell(pair.from ?? pair.to) }}</template>
            </span>
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="nextBefore !== null" class="mt-3 flex justify-center">
      <button type="button" class="load-older" @click="loadOlder">Load older</button>
    </div>

    <FeatureGate name="organizations:audit-log">
      <template #locked>
        <div class="cloud-note">
          <span>Export and retention controls for this trail are</span>
          <strong> available on Tokenomics Cloud</strong>
          <button type="button" class="cloud-button" disabled>Export CSV</button>
        </div>
      </template>
    </FeatureGate>
  </StateBlock>
</template>

<style scoped>
.th {
  height: 26px;
  padding: 0 10px;
  font-weight: 500;
  border-bottom: 1px solid var(--line);
}

.row:hover {
  background: rgb(var(--surface-inset-rgb) / 0.7);
}

.td {
  padding: 8px 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.6);
  vertical-align: top;
}

.diff-pair {
  display: inline-block;
  margin-right: 10px;
}

.load-older {
  padding: 6px 14px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
}
.load-older:hover {
  background: var(--surface);
}

.cloud-note {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 16px;
  padding: 10px 12px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
}

.cloud-button {
  margin-left: auto;
  padding: 4px 10px;
  border-radius: var(--r-xs);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  cursor: not-allowed;
}
</style>
