<script setup lang="ts">
/* One page for a repository and for a pull request.
 *
 * A pull request is a repository question with one more filter on it, so
 * answering them on separate pages would mean two sets of arithmetic to keep in
 * agreement. The seat framing is the point of the page: when everyone involved
 * is on a subscription, nothing was invoiced, and the derived figure becomes
 * "what this would have cost on the API" -- which is the number that makes the
 * seat decision reviewable. */
import { computed } from 'vue'
import { useRoute } from 'vue-router'

import { useSubjectDetail } from '@/api/queries'
import PageHeader from '@/components/shell/PageHeader.vue'
import SessionList from '@/components/SessionList.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import DeveloperAvatar from '@/components/ui/DeveloperAvatar.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatCount, formatPercent, formatTokens } from '@/lib/format'
import { modelSummary } from '@/lib/series'
import { useDateRange } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const route = useRoute()
const { slug, name } = useTenant()
const { start, end } = useDateRange()

const repoKey = computed(() => String(route.params.repoKey ?? ''))
const prNumber = computed(() => {
  const raw = route.params.number
  return raw ? Number(raw) : null
})

const query = useSubjectDetail({ slug, start, end }, repoKey, prNumber)
const data = computed(() => query.data.value)

const title = computed(() =>
  prNumber.value ? `#${prNumber.value}` : repoKey.value.replace(/^[^/]+\//, ''),
)

/* Two different answers, and only one of them is a percentage.
 *
 * A share needs a denominator, which only a pull request has -- it is the diff
 * that says how many files the change touched. A repository has no such number,
 * so the honest figure there is the count itself: how many distinct files an
 * agent edited. Showing an em dash instead reported nothing for the majority of
 * agent work, which never reaches a pull request at all. */
const aiFiles = computed(() => data.value?.ai_files ?? null)
const aiShare = computed(() =>
  aiFiles.value && aiFiles.value.share !== null ? aiFiles.value : null,
)
const touchedFiles = computed(() => aiFiles.value?.touched_files ?? 0)
</script>

<template>
  <div>
    <PageHeader :org="name" :title="title" :subtitle="repoKey" />

    <div class="flex flex-col gap-5 p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <template v-if="data">
          <!-- The saving, stated as a saving. Everyone on seats means nothing
               was invoiced, so leading with "$0 billed" alone would hide the
               only figure that makes the seat worth reviewing. -->
          <AppPanel v-if="data.everyone_on_seats && data.seat_covered_cost.value" class="saving">
            <p class="text-sm text-muted">Covered by subscription seats</p>
            <p class="mt-1 text-2xl text-strong tnum">
              <MetricValue :metric="data.seat_covered_cost" />
            </p>
            <p class="mt-2 text-sm text-muted">
              Nothing was invoiced for this work. That is what the same tokens would have cost at
              pay-as-you-go API rates — the saving from putting everyone on a plan.
            </p>
          </AppPanel>

          <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            <div class="tile">
              <p class="text-sm text-muted">Billed</p>
              <p class="mt-1.5 text-2xl text-strong tnum">
                <MetricValue :metric="data.billed_cost" />
              </p>
              <p class="mt-2 text-sm text-faint">Actual API usage</p>
            </div>
            <div class="tile">
              <p class="text-sm text-muted">Seat-covered</p>
              <p class="mt-1.5 text-2xl text-strong tnum">
                <MetricValue :metric="data.seat_covered_cost" />
              </p>
              <p class="mt-2 text-sm text-faint">At API rates</p>
            </div>
            <div class="tile">
              <p class="text-sm text-muted">Tokens</p>
              <p class="mt-1.5 text-2xl text-strong tnum">
                {{ formatTokens(data.tokens.total.value ?? 0) }}
              </p>
              <p class="mt-2 text-sm text-faint">
                {{ formatTokens(data.tokens.cache_read.value ?? 0) }} cache reads
              </p>
            </div>
            <div class="tile">
              <p class="text-sm text-muted">Agent-touched files</p>
              <p class="mt-1.5 text-2xl text-strong tnum">
                <template v-if="aiShare">{{
                  formatPercent((aiShare.share ?? 0) * 100)
                }}</template>
                <template v-else-if="touchedFiles">{{ formatCount(touchedFiles) }}</template>
                <span v-else class="text-faint">—</span>
              </p>
              <!-- Files, not lines, and said so: we never collect code content,
                   so a line-level figure would be invented. -->
              <p class="mt-2 text-sm text-faint">
                <template v-if="aiShare">
                  {{ formatCount(aiShare.touched_files) }} of
                  {{ formatCount(aiShare.changed_files ?? 0) }} changed files, approximate
                </template>
                <template v-else-if="touchedFiles">
                  Distinct files an agent edited. A share needs a pull request to compare against.
                </template>
                <template v-else>Needs a connected pull request to compare against</template>
              </p>
            </div>
          </div>

          <AppPanel flush>
            <table class="w-full text-sm">
              <thead>
                <tr>
                  <th class="th text-left">Developer</th>
                  <th class="th text-left">Models</th>
                  <th class="th text-right">Billed</th>
                  <th class="th text-right">Seat-covered</th>
                  <th class="th text-right">Tokens</th>
                  <th class="th text-right">Requests</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="person in data.contributors" :key="person.developer_id" class="row">
                  <td class="td text-strong">
                    <span class="flex items-center gap-2">
                      <DeveloperAvatar :src="person.avatar_url" :email="person.user_email" />
                      <span>{{ person.user_email || person.developer_id }}</span>
                      <span v-if="person.on_seat" class="text-xs text-faint">on a seat</span>
                    </span>
                  </td>
                  <td class="td text-muted">{{ modelSummary(person.models) }}</td>
                  <td class="td num"><MetricValue :metric="person.billed_cost" /></td>
                  <td class="td num"><MetricValue :metric="person.seat_covered_cost" /></td>
                  <td class="td num text-muted">{{ formatTokens(person.tokens.value ?? 0) }}</td>
                  <td class="td num text-muted">{{ formatCount(person.requests) }}</td>
                </tr>
              </tbody>
            </table>
            <p v-if="!data.contributors.length" class="py-10 text-center text-sm text-muted">
              No agent activity recorded here in this range.
            </p>
          </AppPanel>

          <!-- The PR route passes prNumber (resolved against session_pr_link,
               backend/analytics/sessions.py), narrowing to sessions this PR
               was actually linked to; the repo route has no PR number and
               keeps its existing repoKey filter -- every session on the
               repository in range. -->
          <AppPanel title="Sessions" flush>
            <SessionList
              :slug="slug"
              :start="start"
              :end="end"
              :repo-key="prNumber ? undefined : repoKey"
              :pr-number="prNumber"
            />
          </AppPanel>
        </template>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.saving {
  padding: 18px 20px;
}
.tile {
  padding: 16px 18px;
  border: 1px solid rgb(var(--line-rgb));
  border-radius: 6px;
  background: rgb(var(--surface-raised-rgb));
}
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
</style>
