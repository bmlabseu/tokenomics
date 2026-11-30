<script setup lang="ts">
/* Which seats earned their money, and which did not.
 *
 * The org already gets one number ("did the seats pay for themselves") from the
 * overview. This is the "which ones" view behind it: one heavy user's surplus
 * can cancel a colleague's unused seat inside a single figure, so the row worth
 * acting on is the one the total hides. Rows arrive most-idle-first from the
 * backend, and the idle total covers every seat including withheld ones. */
import { computed } from 'vue'
import { RouterLink } from 'vue-router'

import { useSeats } from '@/api/queries'
import type { SeatVerdict } from '@/api/types'
import PlanCycles from '@/components/PlanCycles.vue'
import QuotaPanel from '@/components/QuotaPanel.vue'
import PageHeader from '@/components/shell/PageHeader.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatCount, formatUsd, micros } from '@/lib/format'
import { useDateRange } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
const { start, end } = useDateRange()
const query = useSeats({ slug, start, end })

const data = computed(() => query.data.value ?? null)
const suppressed = computed(() => data.value?.suppressed === true)

const VERDICT: Record<SeatVerdict, { label: string; tone: string }> = {
  idle: { label: 'Idle', tone: 'warning' },
  earning: { label: 'Earning', tone: 'positive' },
  // Not priced: no published or negotiated rate, so "idle" would report a seat
  // as wasted when what we lack is its price.
  unpriced: { label: 'Unpriced', tone: 'muted' },
}

const teamsLink = computed(() => `/teams?org=${encodeURIComponent(slug.value)}`)
</script>

<template>
  <div>
    <PageHeader
      title="Seats"
      :org="name"
      subtitle="Subscription seats, and how much of each went unconsumed by the work it covered."
    />

    <div class="p-6">
      <section class="mb-6">
        <h2 class="mb-3 text-sm font-medium text-muted">Vendor plan cycles</h2>
        <PlanCycles :slug="slug" />
      </section>

      <section class="mb-6">
        <h2 class="mb-3 text-sm font-medium text-muted">Rate-limit quota</h2>
        <QuotaPanel :slug="slug" />
      </section>

      <StateBlock :status="query.status.value" :error="query.error.value">
        <!-- Policy, not absence: an empty list would read as "no seats". -->
        <AppPanel v-if="suppressed" title="Individual reporting is off">
          <div class="flex items-start gap-3">
            <SuppressedCell
              state="suppressed"
              :reason="'Seats are withheld by the data policy.'"
            />
            <div class="max-w-2xl">
              <p class="text-sm">
                {{ data?.detail }}
              </p>
              <p class="mt-2 text-sm text-muted">
                The idle total below covers every seat, including the {{ data?.withheld_seats }}
                withheld, and names nobody.
              </p>
              <RouterLink :to="teamsLink" class="mt-3 inline-block text-sm link">
                See team rollups instead
              </RouterLink>
            </div>
          </div>
        </AppPanel>

        <template v-else-if="data">
          <div class="mb-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            <div class="tile">
              <p class="text-sm text-muted">Idle seat spend</p>
              <p class="mt-1.5 text-2xl leading-none text-strong tracking-tight tnum">
                {{ formatUsd(micros(data.idle_micros)) }}
              </p>
              <p class="mt-2 text-sm text-faint">Seat money the work did not consume</p>
            </div>
            <div class="tile">
              <p class="text-sm text-muted">Seats</p>
              <p class="mt-1.5 text-2xl leading-none text-strong tracking-tight tnum">
                {{ formatCount(data.seat_count) }}
              </p>
              <p v-if="data.withheld_seats" class="mt-2 text-sm text-faint">
                {{ formatCount(data.withheld_seats) }} withheld by policy
              </p>
              <p v-else class="mt-2 text-sm text-faint">Across the whole organisation</p>
            </div>
            <div v-if="data.unpriced_plans.length" class="tile">
              <p class="text-sm text-muted">Unpriced plans</p>
              <p class="mt-1.5 text-2xl leading-none text-warning tracking-tight tnum">
                {{ data.unpriced_plans.join(', ') }}
              </p>
              <p class="mt-2 text-sm text-faint">
                No rate configured, so these seats cannot be judged idle or earning.
              </p>
            </div>
          </div>

          <AppPanel flush>
            <table class="w-full">
              <thead>
                <tr>
                  <th class="th text-left">Developer</th>
                  <th class="th text-left">Plans</th>
                  <th class="th num">Months</th>
                  <th class="th num">Seat cost</th>
                  <th class="th num">Idle</th>
                  <th class="th text-left">Verdict</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in data.results" :key="row.developer_id" class="row">
                  <td class="td text-strong">
                    {{ row.display_name || row.developer_id }}
                  </td>
                  <td class="td text-muted">{{ row.plans.join(', ') || '—' }}</td>
                  <td class="td num">{{ formatCount(row.months) }}</td>
                  <td class="td num">{{ formatUsd(micros(row.seat_micros)) }}</td>
                  <td class="td num">{{ formatUsd(micros(row.idle_micros)) }}</td>
                  <td class="td">
                    <span class="badge" :class="`badge-${VERDICT[row.verdict].tone}`">
                      {{ VERDICT[row.verdict].label }}
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>

            <p v-if="!data.results.length" class="py-10 text-center text-sm text-muted">
              No subscription seats in this range.
            </p>
          </AppPanel>
        </template>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.tile {
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-lg);
  box-shadow: var(--elev-1);
}

.th {
  height: 28px;
  padding: 0 10px;
  border-bottom: 1px solid var(--line);
  background: rgb(var(--surface-inset-rgb) / 0.55);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  font-weight: 500;
  white-space: nowrap;
}

.row:hover {
  background: rgb(var(--surface-inset-rgb) / 0.7);
}

.td {
  height: var(--row-h);
  padding: 0 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.55);
  font-size: var(--fs-base);
  white-space: nowrap;
}

.badge {
  display: inline-block;
  padding: 1px 7px;
  border-radius: var(--r-xs);
  font-size: var(--fs-sm);
}
.badge-positive {
  color: var(--positive);
  box-shadow: inset 0 0 0 1px rgb(var(--positive-rgb) / 0.35);
  background: rgb(var(--positive-rgb) / 0.08);
}
.badge-warning {
  color: var(--warning);
  box-shadow: inset 0 0 0 1px rgb(var(--warning-rgb) / 0.35);
  background: rgb(var(--warning-rgb) / 0.08);
}
.badge-muted {
  color: var(--ink-muted);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  background: var(--surface-inset);
}

.link {
  color: var(--accent-quiet);
  text-decoration: underline;
  text-underline-offset: 2px;
}
</style>
