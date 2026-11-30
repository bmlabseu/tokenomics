<script setup lang="ts">
/* Loading, error and empty in one place, so no screen invents its own.
 *
 * A 404 is rendered as "no such organisation" rather than "forbidden": the
 * backend answers 404 for a tenant you cannot see, deliberately, and the UI
 * must not undo that by guessing. */
import { computed } from 'vue'

import { ApiError } from '@/api/client'

const props = defineProps<{
  status: 'pending' | 'error' | 'success'
  error?: unknown
  empty?: boolean
  emptyTitle?: string
  emptyDetail?: string
}>()

const message = computed(() => {
  const error = props.error
  if (error instanceof ApiError) {
    if (error.isMissing) return 'No such organisation, or you do not have access to it.'
    if (error.isUnauthenticated) return 'Your session has expired. Sign in again to continue.'
    if (error.isRetryable) return `${error.message} This is retryable — try again in a moment.`
    return error.message
  }
  return error instanceof Error ? error.message : 'Something went wrong loading this view.'
})
</script>

<template>
  <div v-if="status === 'pending'" class="block-state" role="status" aria-busy="true">
    <span class="shimmer" />
    <span class="shimmer w-2/3" />
    <span class="shimmer w-1/2" />
  </div>

  <div v-else-if="status === 'error'" class="block-state text-sm">
    <p class="text-critical">{{ message }}</p>
    <slot name="error-actions" />
  </div>

  <div v-else-if="empty" class="block-state text-center">
    <p class="text-md text-strong">{{ emptyTitle ?? 'Nothing in this range' }}</p>
    <p class="mt-1 text-sm text-muted">
      {{ emptyDetail ?? 'Widen the date range, or check that agents are reporting.' }}
    </p>
    <slot name="empty-actions" />
  </div>

  <slot v-else />
</template>

<style scoped>
.block-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 40px 16px;
}

.shimmer {
  display: block;
  width: 100%;
  max-width: 420px;
  height: 10px;
  border-radius: var(--r-xs);
  background: linear-gradient(
    90deg,
    var(--surface-inset) 0%,
    rgb(var(--line-rgb) / 0.75) 50%,
    var(--surface-inset) 100%
  );
  background-size: 200% 100%;
  animation: sweep 1.4s ease-in-out infinite;
}

@keyframes sweep {
  to {
    background-position: -200% 0;
  }
}
</style>
