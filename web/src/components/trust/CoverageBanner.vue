<script setup lang="ts">
/* Attribution coverage, as a threshold state machine rather than a gradient.
 *
 * A bar that slides smoothly from green to red gives a reader no moment at
 * which the number stops being fine, so the escalation is stepped and the copy
 * changes with it:
 *
 *   >= 95%   a chip, nothing more
 *   85-95%   one line
 *   70-85%   the full banner
 *   < 70%    the full banner, and it cannot be dismissed
 *
 * The lead is always absolute money. '$1,842 unattributed' is a number someone
 * can act on; '91.4% attributed' is a number someone can feel fine about. */
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'

import type { Coverage } from '@/api/types'
import { RUNG_LABEL } from '@/lib/attribution'
import {
  formatCount,
  formatPercent,
  formatShare,
  formatUsd,
  micros,
  pluralize,
} from '@/lib/format'

const props = withDefaults(
  defineProps<{
    coverage: Coverage
    /** Where the "fix this" links should point. */
    setupTo?: string
    dismissKey?: string
    /** Whether attribution was even possible in this range. False when there
     *  are no pull requests to attribute to. */
    attributable?: boolean
  }>(),
  { setupTo: '/setup', dismissKey: 'coverage', attributable: true },
)

type Level = 'none' | 'chip' | 'line' | 'banner' | 'blocking'

const pct = computed(() => props.coverage.attributed_pct)

const level = computed<Level>(() => {
  // No spend at all has no coverage. Claiming 0% would be a false alarm.
  if (pct.value === null || props.coverage.total === 0) return 'none'
  // Nor is 0% a gap when nothing could have been attributed in the first place:
  // with no pull requests in range there is no denominator, and escalating here
  // tells an org that has not connected a repository that its instrumentation
  // is broken. The banner is for a real coverage hole, not for an empty page.
  if (!props.attributable) return 'none'
  if (pct.value >= 95) return 'chip'
  if (pct.value >= 85) return 'line'
  if (pct.value >= 70) return 'banner'
  return 'blocking'
})

const unattributed = computed(() => micros(props.coverage.unattributed))
const unattributedMoney = computed(() => formatUsd(unattributed.value, { estimated: true }))
const unattributedShare = computed(() =>
  formatShare(props.coverage.unattributed, props.coverage.total, 1),
)

const segments = computed(() => {
  const total = props.coverage.total || 1
  return (
    [
      { key: 'exact', value: props.coverage.exact },
      { key: 'inferred_strong', value: props.coverage.inferred_strong },
      { key: 'inferred_weak', value: props.coverage.inferred_weak },
      { key: 'unattributed', value: props.coverage.unattributed },
    ] as const
  )
    .filter((segment) => segment.value > 0)
    .map((segment) => ({
      ...segment,
      width: `${(100 * segment.value) / total}%`,
      title: `${RUNG_LABEL[segment.key]}: ${formatUsd(micros(segment.value), {
        estimated: true,
      })} (${formatShare(segment.value, total, 1)})`,
    }))
})

// Price-book confidence (Feature 2c) is an orthogonal concern to attribution
// coverage above -- a request can be placed on the right PR and still be
// unpriced, or vice versa -- so it renders as an independent notice rather
// than another rung on the `level` state machine. `queries.coverage()` only
// grew these fields once WS-B's patch lands on top of WS-A's endpoint; until
// then (or against an older cached response) they are simply absent, so
// every read here is optional and defaults to "nothing to show" rather than
// assuming the shape.
type CoverageWithPricing = Coverage & {
  priced_unpriced?: number
  unpriced_models?: { provider: string; model: string; first_seen_at: string }[]
}

const unpricedCount = computed(() => (props.coverage as CoverageWithPricing).priced_unpriced ?? 0)
const unpricedModels = computed(
  () => (props.coverage as CoverageWithPricing).unpriced_models ?? [],
)
const showUnpricedNotice = computed(() => unpricedCount.value > 0)
const unpricedModelNames = computed(() =>
  unpricedModels.value
    .slice(0, 3)
    .map((m) => m.model)
    .join(', '),
)

// The template groups the attribution state machine and this notice under one
// `<template v-if="level !== 'none' || showUnpricedNotice">` rather than two
// separate top-level `v-if`s. Two independent conditionals would each leave
// their own placeholder comment behind even when both are false, silently
// turning "renders nothing at all" (CoverageBanner.spec.ts pins this for an
// empty range) into two empty comment nodes instead of the one it expects.

const storageKey = computed(
  () => `tokenomics.coverage.dismissed.${props.dismissKey}.${level.value}`,
)
const dismissed = ref(readDismissed())

function readDismissed(): boolean {
  try {
    return localStorage.getItem(storageKey.value) === '1'
  } catch {
    return false
  }
}

function dismiss() {
  dismissed.value = true
  try {
    localStorage.setItem(storageKey.value, '1')
  } catch {
    // Private browsing. The banner reappears next load, which is the safe way
    // for this control to fail.
  }
}

// Below 70% the reader is looking at a breakdown that misses a third of the
// money. There is no state in which hiding that is the right default.
const dismissible = computed(() => level.value === 'banner')
const visible = computed(() => !(dismissible.value && dismissed.value))
</script>

<template>
  <template v-if="level !== 'none' || showUnpricedNotice">
    <div v-if="level === 'chip'" class="inline-flex items-center gap-2 text-xs text-muted">
      <span class="track w-16" :title="`${formatPercent(pct)} of spend placed on a pull request`">
        <span
          v-for="segment in segments"
          :key="segment.key"
          class="seg"
          :class="`seg-${segment.key}`"
          :style="{ width: segment.width }"
          :title="segment.title"
        />
      </span>
      <span class="num">{{ formatPercent(pct) }} attributed</span>
    </div>

    <p v-else-if="level === 'line'" class="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
      <span class="text-strong num">{{ unattributedMoney }}</span>
      <span class="text-muted">
        unattributed ({{ unattributedShare }} of spend) — not placed on any pull request.
      </span>
      <RouterLink :to="setupTo" class="link">Check agent setup</RouterLink>
    </p>

    <section
      v-else-if="visible && (level === 'banner' || level === 'blocking')"
      class="banner"
      :class="level === 'blocking' ? 'is-blocking' : 'is-warning'"
      role="status"
    >
      <div class="flex items-start justify-between gap-4">
        <div class="min-w-0">
          <h3 class="text-md">
            <span class="num tracking-tight">{{ unattributedMoney }}</span>
            <span class="text-muted font-normal">
              of measured spend is not on any pull request</span
            >
          </h3>
          <p class="mt-1 text-sm text-muted">
            That is {{ unattributedShare }} of the
            {{ formatUsd(micros(coverage.total), { estimated: true }) }} in this range. Every
            per-PR, per-developer and per-team figure below excludes it, so the columns will not
            add up to your invoice.
          </p>

          <ul class="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-sm">
            <li>
              <RouterLink :to="setupTo" class="link">Machines not running the hook</RouterLink>
              <span class="text-faint"> — spend arrives with no repository or branch</span>
            </li>
            <li>
              <RouterLink :to="setupTo" class="link"
                >Unrecognised developer identities</RouterLink
              >
              <span class="text-faint">
                — the address in the agent is not a Tokenomics login</span
              >
            </li>
          </ul>
        </div>

        <button
          v-if="dismissible"
          type="button"
          class="dismiss"
          aria-label="Dismiss coverage notice"
          @click="dismiss"
        >
          ×
        </button>
      </div>

      <span class="track mt-3 block h-[6px] w-full">
        <span
          v-for="segment in segments"
          :key="segment.key"
          class="seg"
          :class="`seg-${segment.key}`"
          :style="{ width: segment.width }"
          :title="segment.title"
        />
      </span>
    </section>

    <p v-if="showUnpricedNotice" class="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
      <span class="text-strong num">{{ formatCount(unpricedCount) }}</span>
      <span class="text-muted">
        {{ pluralize(unpricedCount, 'request') }} could not be priced — no rate matched
        <template v-if="unpricedModelNames">({{ unpricedModelNames }})</template>
        <template v-else>the model on record</template>, so their cost reads as $0 rather than
        unknown.
      </span>
    </p>
  </template>
</template>

<style scoped>
.track {
  display: inline-flex;
  height: 6px;
  overflow: hidden;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
}

.seg {
  display: block;
  height: 100%;
}

/* Same saturation ramp as AttributionChip -- one visual language for the
 * ladder, whether it is three bars or a stacked track. */
.seg-exact {
  background: rgb(var(--ink-strong-rgb));
}
.seg-inferred_strong {
  background: rgb(var(--ink-muted-rgb));
}
.seg-inferred_weak {
  background: rgb(var(--ink-faint-rgb));
}
/* Unattributed is not a weaker rung, it is the absence of one, and it is the
 * only part of the bar anyone can act on. */
.seg-unattributed {
  background: repeating-linear-gradient(
    -45deg,
    rgb(var(--severe-rgb) / 0.9) 0 3px,
    rgb(var(--severe-rgb) / 0.5) 3px 6px
  );
}

.banner {
  padding: 14px 16px;
  border-radius: var(--r-lg);
  border: 1px solid;
}

.is-warning {
  background: rgb(var(--warning-rgb) / 0.07);
  border-color: rgb(var(--warning-rgb) / 0.35);
}

.is-blocking {
  background: rgb(var(--severe-rgb) / 0.08);
  border-color: rgb(var(--severe-rgb) / 0.45);
}

.dismiss {
  flex: none;
  width: 24px;
  height: 24px;
  border-radius: var(--r-sm);
  color: var(--ink-muted);
  font-size: 18px;
  line-height: 1;
}
.dismiss:hover {
  background: var(--surface-raised);
  color: var(--ink-strong);
}

.link {
  color: var(--accent-quiet);
  text-decoration: underline;
  text-underline-offset: 2px;
  text-decoration-thickness: 1px;
}
.link:hover {
  color: var(--accent);
}
</style>
