<script setup lang="ts">
/* The stats strip / context meter / turn timeline for one session.
 *
 * Unlike every other analytics page this is not windowed by date -- a session
 * has its own fixed span, so there is no range control here. Every figure
 * arrives as a `Metric` envelope (invariant 6) and `MetricValue` already knows
 * how to render `estimated` and `suppressed` on its own; the one thing it
 * cannot know is the difference between "suppressed by policy" and "this
 * agent structurally never reports this figure" (`ttft_ms`/`decode_ms`/
 * `context` are omitted, not nulled, when the underlying signal never
 * existed -- see `analytics.sessions`), so those get their own not-applicable
 * treatment here instead of a bare dash. */
import { computed } from 'vue'
import { RouterLink, useRoute } from 'vue-router'

import { useSessionDetail } from '@/api/queries'
import ContextMeter from '@/components/ContextMeter.vue'
import PageHeader from '@/components/shell/PageHeader.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import SuppressedCell from '@/components/trust/SuppressedCell.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import TurnTimeline from '@/components/TurnTimeline.vue'
import { formatTimestamp } from '@/lib/format'
import { modelSummary } from '@/lib/series'
import { useTenant } from '@/lib/useTenant'

const route = useRoute()
const { slug, name } = useTenant()

const sessionId = computed(() => String(route.params.sessionId ?? ''))
const query = useSessionDetail(slug, sessionId)
const data = computed(() => query.data.value)

const developersLink = computed(() => `/developers?org=${encodeURIComponent(slug.value)}`)

const subtitle = computed(() => {
  const panel = data.value
  if (!panel) return undefined
  const parts = [panel.tool]
  if (panel.repo_key)
    parts.push(panel.branch ? `${panel.repo_key} @ ${panel.branch}` : panel.repo_key)
  return parts.join(' — ')
})

const timespan = computed(() => {
  const panel = data.value
  if (!panel || !panel.started_at) return null
  const start = formatTimestamp(panel.started_at)
  const end = panel.ended_at ? formatTimestamp(panel.ended_at) : null
  return end && end !== start ? `${start} – ${end}` : start
})
</script>

<template>
  <div>
    <PageHeader :title="sessionId" :org="name" :subtitle="subtitle" :show-range="false" />

    <div class="flex flex-col gap-5 p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <template v-if="data">
          <AppPanel v-if="data.suppressed" title="Individual figures are withheld">
            <div class="flex items-start gap-3">
              <SuppressedCell
                state="suppressed"
                reason="This session belongs to a developer this organisation's data policy does not let you name."
              />
              <div class="max-w-2xl">
                <p class="text-sm text-muted">
                  This organisation reports team-level rollups only, and this session is not your
                  own. The shape below is real; every figure is withheld.
                </p>
                <RouterLink :to="developersLink" class="mt-3 inline-block text-sm link">
                  See team rollups instead
                </RouterLink>
              </div>
            </div>
          </AppPanel>

          <p v-if="timespan" class="text-sm text-faint">{{ timespan }}</p>
          <p v-if="data.models.length" class="text-sm text-muted">
            {{ modelSummary(data.models) }}
          </p>

          <AppPanel title="Stats">
            <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <div class="tile">
                <p class="text-sm text-muted">Turns</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.turns" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Steps</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.steps" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Requests</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.requests" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Tool time</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.tool_ms" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">LLM time</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.llm_ms" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Time to first token</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue v-if="data.ttft_ms" :metric="data.ttft_ms" />
                  <SuppressedCell
                    v-else
                    state="not-applicable"
                    reason="This agent does not report a first-token timestamp."
                  />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Decode time</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue v-if="data.decode_ms" :metric="data.decode_ms" />
                  <SuppressedCell
                    v-else
                    state="not-applicable"
                    reason="This agent does not report a decode span."
                  />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Uncached input</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.tokens.uncached_input" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Cache read</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.tokens.cache_read" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Cache write</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.tokens.cache_write" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Output</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.tokens.output" />
                </p>
              </div>
              <div class="tile">
                <p class="text-sm text-muted">Reasoning</p>
                <p class="mt-1.5 text-2xl text-strong tnum">
                  <MetricValue :metric="data.tokens.reasoning" />
                </p>
              </div>
            </div>
          </AppPanel>

          <AppPanel v-if="data.context" title="Context window">
            <ContextMeter :context="data.context" />
          </AppPanel>

          <AppPanel title="Timeline" flush>
            <TurnTimeline :timeline="data.timeline" />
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
</style>
