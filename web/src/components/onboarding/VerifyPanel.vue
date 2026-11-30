<script setup lang="ts">
/* "Waiting for your first event".
 *
 * Every failure mode on this path is silent -- Claude Code drops telemetry on
 * an export error without saying so -- which is why each check carries a hint
 * rather than a tick. The hint is the product here; the tick is decoration. */
import { computed } from 'vue'

import type { VerifyResponse } from '@/api/types'
import AppButton from '@/components/ui/AppButton.vue'
import { formatTimestamp } from '@/lib/format'

const props = defineProps<{
  data: VerifyResponse | undefined
  polling: boolean
  fetching: boolean
}>()

const emit = defineEmits<{ start: []; recheck: [] }>()

const HEADLINE: Record<VerifyResponse['status'], { title: string; detail: string }> = {
  waiting: {
    title: 'Waiting for your first event',
    detail:
      'Run your agent once in a git working tree. Logs export every 20 seconds and metrics every 30, so allow about a minute.',
  },
  partial: {
    title: 'Partly reporting',
    detail:
      'Some signals are arriving and some are not. Each unfinished check below says what is missing and why it matters.',
  },
  ok: {
    title: 'Reporting',
    detail: 'Every check passed. Spend from this machine is being attributed.',
  },
}

const headline = computed(() => HEADLINE[props.data?.status ?? 'waiting'])
</script>

<template>
  <div>
    <div class="flex items-start justify-between gap-4">
      <div>
        <h3 class="text-md" :class="data?.status === 'ok' ? 'text-positive' : ''">
          {{ headline.title }}
        </h3>
        <p class="mt-1 max-w-xl text-sm text-muted">{{ headline.detail }}</p>
      </div>
      <AppButton v-if="!polling" variant="secondary" @click="emit('start')">
        Check for events
      </AppButton>
      <AppButton v-else variant="ghost" :loading="fetching" @click="emit('recheck')">
        {{ fetching ? 'Checking' : 'Check again' }}
      </AppButton>
    </div>

    <ul v-if="data" class="mt-4 flex flex-col gap-px overflow-hidden rounded-md border">
      <li v-for="check in data.checks" :key="check.id" class="check">
        <span class="dot" :class="check.ok ? 'dot-ok' : 'dot-wait'" aria-hidden="true" />
        <div class="min-w-0 flex-1">
          <div class="flex flex-wrap items-baseline gap-x-2">
            <span :class="check.ok ? 'text-strong' : 'text-ink'">{{ check.label }}</span>
            <span v-if="check.last_seen" class="text-xs text-faint num">
              last seen {{ formatTimestamp(check.last_seen) }}
            </span>
          </div>
          <p v-if="check.hint" class="mt-1 text-sm text-muted">{{ check.hint }}</p>
        </div>
      </li>
    </ul>

    <p v-if="data" class="mt-2 text-xs text-faint">
      Checks look back {{ data.window_hours }} hours.
    </p>
  </div>
</template>

<style scoped>
.check {
  display: flex;
  gap: 10px;
  padding: 10px 12px;
  background: var(--surface);
}

.dot {
  margin-top: 5px;
  width: 7px;
  height: 7px;
  flex: none;
  border-radius: 50%;
}
.dot-ok {
  background: var(--positive);
}
/* Not red. A check that has not passed yet during onboarding is a pending
 * state, not a failure, and colouring it critical makes a first run feel broken. */
.dot-wait {
  background: transparent;
  box-shadow: inset 0 0 0 1.5px var(--ink-faint);
}
</style>
