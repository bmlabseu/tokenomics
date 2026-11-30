<script setup lang="ts">
/* Plan, subscription status, and this month's meter -- read-only.
 *
 * Self-contained, like the other settings panels: it runs its own query so
 * SettingsView just drops it into a panel. Checkout and invoicing live in
 * the private overlay; this is the core, read-only surface
 * docs/commercial-model.md's phase 1 specifies. */
import { computed } from 'vue'

import { useBilling } from '@/api/queries'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatCount, formatTimestamp, formatUsd, micros } from '@/lib/format'

const props = defineProps<{ slug: string }>()
const slug = computed(() => props.slug)

const query = useBilling(slug)
const billing = computed(() => query.data.value ?? null)

const STATUS_LABEL: Record<string, string> = {
  trialing: 'Trialing',
  active: 'Active',
  past_due: 'Past due',
  cancelled: 'Cancelled',
}
</script>

<template>
  <StateBlock :status="query.status.value" :error="query.error.value">
    <div v-if="billing" class="flex flex-col gap-4">
      <div v-if="!billing.plan" class="cloud-note">
        <span>No subscription on this tenant -- ingest and read access are unrestricted.</span>
      </div>

      <template v-else>
        <dl class="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div>
            <dt class="label">Plan</dt>
            <dd class="value">{{ billing.plan.name }}</dd>
          </div>
          <div>
            <dt class="label">Status</dt>
            <dd class="value">{{ STATUS_LABEL[billing.status ?? ''] ?? billing.status }}</dd>
          </div>
          <div v-if="billing.trial_ends_at">
            <dt class="label">Trial ends</dt>
            <dd class="value">{{ formatTimestamp(billing.trial_ends_at) }}</dd>
          </div>
          <div>
            <dt class="label">Current period</dt>
            <dd class="value">
              {{ billing.current_period_start }} – {{ billing.current_period_end }}
            </dd>
          </div>
        </dl>

        <div class="grid grid-cols-2 gap-3 sm:grid-cols-3">
          <div>
            <dt class="label">Seats used{{ billing.meter_closed ? ' (closed)' : '' }}</dt>
            <dd class="value">
              {{
                billing.seats_used.value === null ? '—' : formatCount(billing.seats_used.value)
              }}
              <span v-if="billing.seat_limit" class="text-faint">
                / {{ billing.seat_limit }}</span
              >
            </dd>
          </div>
          <div>
            <dt class="label">Requests used</dt>
            <dd class="value">
              {{
                billing.requests_used.value === null
                  ? '—'
                  : formatCount(billing.requests_used.value)
              }}
            </dd>
          </div>
          <div>
            <dt class="label">Requests included</dt>
            <dd class="value">
              {{
                billing.requests_included.value === null
                  ? '—'
                  : formatCount(billing.requests_included.value)
              }}
            </dd>
          </div>
          <div>
            <dt class="label">Seat price</dt>
            <dd class="value">
              {{ formatUsd(micros(billing.plan.seat_price_micros)) }}/seat/month
            </dd>
          </div>
          <div>
            <dt class="label">Overage</dt>
            <dd class="value">
              {{ formatUsd(micros(billing.plan.overage_price_micros_per_100k)) }} / 100k requests
            </dd>
          </div>
        </div>
      </template>
    </div>
  </StateBlock>
</template>

<style scoped>
.label {
  font-size: var(--fs-xs);
  color: var(--ink-muted);
}

.value {
  margin-top: 2px;
  font-size: var(--fs-md);
  font-weight: 500;
}

.cloud-note {
  padding: 10px 12px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
}
</style>
