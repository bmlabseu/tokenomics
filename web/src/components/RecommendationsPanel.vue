<script setup lang="ts">
/* Cost recommendations: one row per detector finding, "N measured · M
 * estimated" up top, admin-only status actions.
 *
 * Self-contained like NotificationsPanel: it runs its own query so both
 * RecommendationsView and OverviewView's top-3 embed can drop it in without
 * threading state through a parent. `limit` caps how many rows render (the
 * Overview embed passes 3), while the summary counts and the "measured /
 * estimated" split always reflect the full list -- capping the display must
 * not make the honesty header lie about what exists. */
import { computed, ref } from 'vue'

import {
  useNotificationTargets,
  useRecommendations,
  useTestRecommendation,
  useUpdateRecommendationStatus,
} from '@/api/queries'
import type { Recommendation, RecommendationStatus, RecommendationVerdict } from '@/api/types'
import MetricValue from '@/components/trust/MetricValue.vue'
import AppButton from '@/components/ui/AppButton.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp } from '@/lib/format'
import { useSessionStore } from '@/stores/session'

const props = withDefaults(defineProps<{ slug: string; limit?: number }>(), { limit: undefined })
const slug = computed(() => props.slug)

const query = useRecommendations(slug)
const updateStatus = useUpdateRecommendationStatus(slug)
const targetsQuery = useNotificationTargets(slug)
const testRecommendation = useTestRecommendation(slug)

const session = useSessionStore()
// Mirrors AppShell's own `isAdmin` computed: status changes are IsTenantAdmin
// on the backend, and a non-admin who somehow reached this panel should see
// the same rows without the actions that would 403.
const isAdmin = computed(() => session.role === 'owner' || session.role === 'admin')

// Only a live target can actually receive a test send -- a revoked one would
// just come back as a delivery failure, which reads as our bug rather than
// the honest "you removed this" it actually is.
const targets = computed(
  () => targetsQuery.data.value?.targets.filter((target) => !target.revoked_at) ?? [],
)

const summary = computed(() => query.data.value?.summary ?? { measured: 0, estimated: 0 })
const all = computed(() => query.data.value?.recommendations ?? [])
const rows = computed(() =>
  props.limit === undefined ? all.value : all.value.slice(0, props.limit),
)

const KIND_LABEL: Record<Recommendation['kind'], string> = {
  unpriced_models: 'Unpriced models',
  cache_bloat: 'Cache bloat',
  cost_outlier: 'Cost outlier',
  model_mix: 'Model mix',
  context_heavy: 'Context heavy',
  idle_seats: 'Idle seats',
}

const STATUS_LABEL: Record<RecommendationStatus, string> = {
  open: 'Open',
  acknowledged: 'Acknowledged',
  dismissed: 'Dismissed',
  informational: 'Informational',
}

const VERDICT: Record<RecommendationVerdict, { label: string; tone: string }> = {
  pending: { label: 'Pending', tone: 'text-faint' },
  realized: { label: 'Realized', tone: 'text-positive' },
  partial: { label: 'Partial', tone: 'text-warning' },
  no_effect: { label: 'No effect', tone: 'text-critical' },
  not_measurable: { label: 'Not measurable', tone: 'text-faint' },
}

function subjectLabel(row: Recommendation): string {
  return row.subject_key ? `${row.subject_kind}: ${row.subject_key}` : row.subject_kind
}

function acknowledge(row: Recommendation) {
  updateStatus.mutate({ id: row.id, status: 'acknowledged' })
}

function dismiss(row: Recommendation) {
  updateStatus.mutate({ id: row.id, status: 'dismissed' })
}

function reopen(row: Recommendation) {
  updateStatus.mutate({ id: row.id, status: 'open' })
}

// Keyed by recommendation id -- one panel, many rows, each with its own
// pending target choice and its own last result.
const testTarget = ref<Record<number, number | null>>({})
const testResult = ref<{ id: number; success: boolean; error: string } | null>(null)

function sendTest(row: Recommendation) {
  const target = testTarget.value[row.id]
  if (!target) return
  testRecommendation.mutate(
    { id: row.id, target },
    {
      onSuccess: (data) => {
        testResult.value = { id: row.id, success: data.success, error: data.error }
      },
      onError: () => {
        testResult.value = { id: row.id, success: false, error: 'Send failed.' }
      },
    },
  )
}
</script>

<template>
  <div>
    <div class="mb-3 flex items-center justify-between gap-3">
      <h3 class="section-title">
        {{ summary.measured }} measured · {{ summary.estimated }} estimated
      </h3>
    </div>

    <StateBlock
      :status="query.status.value"
      :error="query.error.value"
      :empty="rows.length === 0"
      empty-title="No recommendations yet"
      empty-detail="Detectors run nightly against your own usage; check back after the next run."
    >
      <table class="w-full text-sm">
        <thead>
          <tr class="text-left text-muted">
            <th class="th">Finding</th>
            <th class="th">Subject</th>
            <th class="th">Basis</th>
            <th class="th num">Savings</th>
            <th class="th">Status</th>
            <th class="th">Verdict</th>
            <th v-if="isAdmin" class="th"></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in rows" :key="row.id" class="row">
            <td class="td">{{ KIND_LABEL[row.kind] }}</td>
            <td class="td mono">{{ subjectLabel(row) }}</td>
            <td class="td">
              <span
                class="chip"
                :class="row.basis === 'measured' ? 'chip-measured' : 'chip-estimated'"
              >
                {{ row.basis }}
              </span>
            </td>
            <td class="td num">
              <MetricValue :metric="row.estimated_savings" compact />
              <span v-if="row.realized_savings" class="ml-1 text-xs text-faint">
                (realized: <MetricValue :metric="row.realized_savings" compact />)
              </span>
            </td>
            <td class="td">{{ STATUS_LABEL[row.status] }}</td>
            <td class="td">
              <span :class="VERDICT[row.verdict].tone">{{ VERDICT[row.verdict].label }}</span>
              <span v-if="row.measured_at" class="ml-1 text-xs text-faint">
                {{ formatTimestamp(row.measured_at) }}
              </span>
            </td>
            <td v-if="isAdmin" class="td">
              <div class="flex flex-col items-end gap-1">
                <div v-if="row.status !== 'informational'" class="flex justify-end gap-2">
                  <button
                    v-if="row.status !== 'acknowledged'"
                    type="button"
                    class="action-btn"
                    @click="acknowledge(row)"
                  >
                    Acknowledge
                  </button>
                  <button
                    v-if="row.status !== 'dismissed'"
                    type="button"
                    class="action-btn"
                    @click="dismiss(row)"
                  >
                    Dismiss
                  </button>
                  <button v-else type="button" class="action-btn" @click="reopen(row)">
                    Reopen
                  </button>
                </div>
                <div class="flex justify-end gap-2">
                  <select
                    v-model.number="testTarget[row.id]"
                    class="test-select"
                    :disabled="targets.length === 0"
                    :aria-label="`Send a test of ${KIND_LABEL[row.kind]} to`"
                  >
                    <option :value="null" disabled>Send test to…</option>
                    <option v-for="target in targets" :key="target.id" :value="target.id">
                      {{ target.kind }}: {{ target.address }}
                    </option>
                  </select>
                  <AppButton
                    variant="secondary"
                    size="sm"
                    :disabled="!testTarget[row.id]"
                    :loading="testRecommendation.isPending.value"
                    @click="sendTest(row)"
                  >
                    Send test
                  </AppButton>
                </div>
                <p
                  v-if="testResult && testResult.id === row.id"
                  class="text-xs"
                  :class="testResult.success ? 'text-muted' : 'text-critical'"
                >
                  {{ testResult.success ? 'Test sent.' : `Failed: ${testResult.error}` }}
                </p>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </StateBlock>
  </div>
</template>

<style scoped>
.section-title {
  font-size: var(--fs-md);
  font-weight: 600;
}

.th {
  height: 26px;
  padding: 0 10px;
  font-weight: 500;
  border-bottom: 1px solid var(--line);
}

.th.num {
  text-align: right;
}

.row:hover {
  background: rgb(var(--surface-inset-rgb) / 0.7);
}

.td {
  padding: 8px 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.6);
  vertical-align: top;
}

.td.num {
  text-align: right;
}

.chip {
  display: inline-block;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: var(--fs-xs);
  box-shadow: inset 0 0 0 1px var(--line-strong);
}

/* One neutral hue split by weight, like AttributionChip -- `estimated` is
 * not a worse fact than `measured`, just a different kind of one. */
.chip-measured {
  color: var(--ink-strong);
}
.chip-estimated {
  color: var(--ink-muted);
}

.action-btn {
  padding: 4px 10px;
  border-radius: var(--r-xs);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
}
.action-btn:hover {
  background: var(--surface-inset);
  color: var(--ink-strong);
}

.test-select {
  padding: 4px 8px;
  border-radius: var(--r-xs);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
  max-width: 180px;
}
</style>
