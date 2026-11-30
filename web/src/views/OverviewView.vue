<script setup lang="ts">
/* Overview: what it cost, where it went, and how much of that we can stand
 * behind. The coverage banner sits above the chart deliberately -- reading the
 * hero series before knowing a third of the money is missing from it is the
 * failure mode this whole screen is arranged to prevent. */
import { computed } from 'vue'
import { RouterLink } from 'vue-router'

import { useCostOverTime, useOverview, useSpendFlow, useToolAcceptance } from '@/api/queries'
import type { Metric } from '@/api/types'
import CostOverTimeChart from '@/components/charts/CostOverTimeChart.vue'
import SpendFlowChart, { type SpendFlowModeOption } from '@/components/charts/SpendFlowChart.vue'
import FocusExport from '@/components/FocusExport.vue'
import RecommendationsPanel from '@/components/RecommendationsPanel.vue'
import PageHeader from '@/components/shell/PageHeader.vue'
import CoverageBanner from '@/components/trust/CoverageBanner.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import KpiTile from '@/components/ui/KpiTile.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { buildCostSeries } from '@/lib/costSeries'
import {
  formatCount,
  formatPercent,
  formatShare,
  formatUsdCompact,
  micros,
  parseDay,
  toIsoDay,
} from '@/lib/format'
import { useDateRange } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
const { start, end } = useDateRange()

const current = { slug, start, end }

// The preceding window of equal length, so every KPI has a real baseline
// instead of a sparkline with no number behind it.
const spanDays = computed(() => {
  const days = Math.round(
    (parseDay(end.value).getTime() - parseDay(start.value).getTime()) / 86_400_000,
  )
  return Math.max(1, days)
})
const shift = (iso: string, days: number) => {
  const date = parseDay(iso)
  date.setUTCDate(date.getUTCDate() - days)
  return toIsoDay(date)
}
const previous = {
  slug,
  start: computed(() => shift(start.value, spanDays.value + 1)),
  end: computed(() => shift(end.value, spanDays.value + 1)),
}

const overview = useOverview(current)
const baseline = useOverview(previous)
const costs = useCostOverTime(current)
const tools = useToolAcceptance(current)
const spendFlow = useSpendFlow(current)

// One chart, one segmented control across every flow -- the two privacy-
// separated blocks are never merged into a single *graph* (queries.spend_flow's
// docstring explains why: a repo node's cost would double-count once per
// axis), but only one mode's graph is ever handed to the chart at a time, so
// showing all four as tabs on one instance never risks that. Two of these
// used to be their own side-by-side SpendFlowChart, and the agent one was
// permanently empty in most orgs -- half the panel, dead.
const spendFlowModes = computed<SpendFlowModeOption[]>(() => {
  const person = spendFlow.data.value?.person
  const agent = spendFlow.data.value?.agent
  return [
    { id: 'model_repo', label: 'People · by model', graph: person?.model_repo },
    {
      id: 'developer_repo',
      label: 'People · by developer',
      graph: person?.developer_repo,
      suppressed: person?.developer_repo.suppressed,
      reason: person?.developer_repo.reason,
      detail: person?.developer_repo.detail,
    },
    { id: 'service_model', label: 'Agents · by model', graph: agent?.service_model },
    { id: 'service_repo', label: 'Agents · by repo/PR', graph: agent?.service_repo },
  ]
})

const coverage = computed(() => overview.data.value?.coverage)
const teams = computed(() => overview.data.value?.teams ?? [])

const spend = computed(() => overview.data.value?.spend)

/* Money that actually moved: metered tokens plus prorated seat cost.
 *
 * Deliberately not the derived per-token figure. A seat already paid for its
 * tokens, so adding their API-rate value to a seat bill would invoice the same
 * work twice. That figure becomes the comparison instead, and the difference
 * is what the plans saved. */
const actualSpendMetric = computed(() => {
  const source = spend.value
  return {
    value: source?.total_micros ?? 0,
    unit: 'usd_micros',
    attribution: {},
    estimated: true,
    // A plan with no configured price makes the total a floor, not a fact.
    suppressed: false,
  } satisfies Metric
})

const savingLine = computed(() => {
  const source = spend.value
  if (!source || !source.at_api_rates_micros) return null
  const saved = source.saved_micros
  const amount = formatUsdCompact(micros(Math.abs(saved)))
  return saved >= 0
    ? `Saved ${amount} with subscription plans`
    : `${amount} more than pay-as-you-go would have cost`
})

/* Tokens, not unattributed spend.
 *
 * "Unattributed" meant "did not land on a pull request", and most agent work
 * never does -- so the tile reported a normal way of working as a shortfall.
 * What the number beside total spend should say is how much work was actually
 * done, which is tokens. */
const tokensMetric = computed(() => overview.data.value?.tokens.total ?? null)
const developerCount = computed(() =>
  teams.value.reduce((sum, team) => sum + (team.developers ?? 0), 0),
)

const series = computed(() => buildCostSeries(costs.data.value))

const acceptance = computed(() => tools.data.value?.results.slice(0, 6) ?? [])
</script>

<template>
  <div>
    <PageHeader title="Overview" :org="name" />

    <div class="flex flex-col gap-5 p-6">
      <StateBlock :status="overview.status.value" :error="overview.error.value">
        <template v-if="coverage">
          <div class="mt-5 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            <div class="tile">
              <p class="text-sm text-muted">Total spend</p>
              <p class="mt-1.5 text-2xl leading-none text-strong tracking-tight tnum">
                <MetricValue :metric="actualSpendMetric" />
              </p>
              <p
                v-if="savingLine"
                class="mt-2 text-sm"
                :class="(spend?.saved_micros ?? 0) >= 0 ? 'text-muted' : 'text-warning'"
              >
                {{ savingLine }}
              </p>
              <p v-else class="mt-2 text-sm text-faint">Metered usage and seat costs</p>
              <p v-if="spend && !spend.complete" class="mt-1 text-xs text-faint">
                A floor: {{ spend.unpriced_plans.join(', ') }} has no seat price configured.
              </p>
            </div>
            <KpiTile
              v-if="tokensMetric"
              label="Spent tokens"
              :metric="tokensMetric"
              :baseline="baseline.data.value?.tokens.total.value ?? null"
              better-direction="neutral"
              hint="Input, output and cache reads. Cache reads usually dominate."
            />
            <div class="tile">
              <p class="text-sm text-muted">Attributed</p>
              <p class="mt-1.5 text-2xl leading-none text-strong tracking-tight tnum">
                <SuppressedCell
                  v-if="coverage.attributed_pct === null"
                  state="no-data"
                  reason="No spend in this range, so there is no coverage figure."
                />
                <template v-else>{{ formatPercent(coverage.attributed_pct) }}</template>
              </p>
              <p class="mt-2 text-sm text-faint">
                {{ formatShare(coverage.exact, coverage.total || 1) }} of it exactly
              </p>
            </div>
            <div class="tile">
              <p class="text-sm text-muted">Developers reporting</p>
              <p class="mt-1.5 text-2xl leading-none text-strong tracking-tight tnum">
                {{ formatCount(developerCount) }}
              </p>
              <p class="mt-2 text-sm text-faint">
                across {{ formatCount(teams.length) }} {{ teams.length === 1 ? 'team' : 'teams' }}
              </p>
            </div>
          </div>
        </template>
      </StateBlock>

      <CoverageBanner v-if="coverage" :coverage="coverage" />

      <!-- The legend lives inside the chart, where clicking it toggles a series.
           A second copy in this header would look the same and do nothing. -->
      <AppPanel title="Cost over time" subtitle="Stacked by model. Every figure is estimated.">
        <template #actions>
          <FocusExport />
        </template>
        <StateBlock
          :status="costs.status.value"
          :error="costs.error.value"
          :empty="series.days.length === 0"
          empty-title="No charges in this range"
          empty-detail="Once an agent reports, cost appears here the same day."
        >
          <CostOverTimeChart :series="series" />
        </StateBlock>
      </AppPanel>

      <!-- One full-width chart. Person and agent spend are never merged into
           one graph -- a repo node's cost would otherwise double-count once
           for each axis it is shown against -- but the segmented control
           inside SpendFlowChart only ever hands one mode's graph to ECharts
           at a time, so a single instance covering all four modes is safe. -->
      <AppPanel title="Spend flow" subtitle="Where the money went. Every figure is estimated.">
        <StateBlock :status="spendFlow.status.value" :error="spendFlow.error.value">
          <SpendFlowChart :modes="spendFlowModes" />
        </StateBlock>
      </AppPanel>

      <AppPanel
        title="Tool acceptance"
        subtitle="How often your team kept what the agent proposed, by tool."
      >
        <StateBlock
          :status="tools.status.value"
          :error="tools.error.value"
          :empty="acceptance.length === 0"
          empty-title="No tool decisions recorded"
        >
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-muted">
                <th class="th">Tool</th>
                <th class="th num">Accepted</th>
                <th class="th num">Rejected</th>
                <th class="th num">Rate</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in acceptance" :key="row.tool_name" class="row">
                <td class="td mono">{{ row.tool_name }}</td>
                <td class="td num">{{ formatCount(row.accepted) }}</td>
                <td class="td num">{{ formatCount(row.rejected) }}</td>
                <td class="td num">
                  <SuppressedCell
                    v-if="row.accept_rate === null"
                    state="not-applicable"
                    reason="No decisions recorded for this tool, so there is no rate."
                  />
                  <template v-else>{{ formatPercent(row.accept_rate) }}</template>
                </td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </AppPanel>

      <!-- Top 3 only -- the full, actionable list (with acknowledge/dismiss)
           lives at /recommendations; this is a teaser, not a duplicate of it. -->
      <AppPanel
        title="Recommendations"
        subtitle="Cost signals detected in your own usage. Every figure is estimated or measured, never both."
      >
        <template #actions>
          <RouterLink
            :to="{ name: 'recommendations', query: { org: slug } }"
            class="text-sm link"
          >
            View all
          </RouterLink>
        </template>
        <RecommendationsPanel :slug="slug" :limit="3" />
      </AppPanel>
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
  height: 26px;
  padding: 0 10px;
  font-weight: 500;
  border-bottom: 1px solid var(--line);
}

.row:hover {
  background: rgb(var(--surface-inset-rgb) / 0.7);
}

.td {
  height: var(--row-h);
  padding: 0 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.6);
}
</style>
