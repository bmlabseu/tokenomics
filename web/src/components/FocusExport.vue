<script setup lang="ts">
/* Renders the FOCUS window to CSV or Parquet.
 *
 * Object storage is optional (docs/deployment.md): when it is configured the
 * backend uploads and hands back the object's URI; when it is not, the
 * response is the file itself and this component saves it directly rather
 * than showing a dead end. Either way the caller never has to know which
 * happened before clicking the button -- `exportFocus` reads the response
 * shape and this component reacts to whichever kind it got. */
import { computed, ref } from 'vue'
import { useMutation } from '@tanstack/vue-query'

import { exportFocus, type FocusExportResult } from '@/api/client'
import { ApiError } from '@/api/client'
import AppButton from '@/components/ui/AppButton.vue'
import { formatCount } from '@/lib/format'
import { useDateRange } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const { slug } = useTenant()
const { start, end } = useDateRange()

const format = ref<'csv' | 'parquet'>('csv')

const mutation = useMutation({
  mutationFn: () =>
    exportFocus(slug.value, { start: start.value, end: end.value, format: format.value }),
  onSuccess: (result) => {
    if (result.kind === 'download') saveBlob(result.blob, result.filename)
  },
})

function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  // Never attached to the visible DOM tree; `.click()` works on a detached
  // element in every browser this app supports.
  link.click()
  // Revoked after the click has had a chance to start the save, not
  // immediately -- an eager revoke can race the browser's own read of the
  // blob URL on a slow disk.
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

const result = computed<FocusExportResult | undefined>(() => mutation.data.value)

const errorMessage = computed(() => {
  const error = mutation.error.value
  if (!error) return ''
  return error instanceof ApiError
    ? (error.body.detail ?? 'The export failed.')
    : 'The export failed.'
})
</script>

<template>
  <div class="flex flex-wrap items-center gap-2">
    <select v-model="format" class="select" :disabled="mutation.isPending.value">
      <option value="csv">CSV</option>
      <option value="parquet">Parquet</option>
    </select>
    <AppButton
      variant="secondary"
      size="sm"
      :loading="mutation.isPending.value"
      @click="mutation.mutate()"
    >
      Export FOCUS
    </AppButton>

    <span v-if="result?.kind === 'uploaded'" class="text-xs text-muted">
      Uploaded {{ formatCount(result.rows) }} rows to
      <code class="rounded bg-[--surface-inset] px-1 py-0.5">{{ result.location }}</code>
    </span>
    <span v-else-if="result?.kind === 'download'" class="text-xs text-muted">
      Downloaded {{ formatCount(result.rows) }} rows — object storage is not configured, so this
      deployment sends the file directly.
    </span>
    <span v-if="errorMessage" class="text-xs text-critical" role="alert">{{ errorMessage }}</span>
  </div>
</template>

<style scoped>
.select {
  border: 1px solid var(--line);
  border-radius: var(--r-sm);
  background: var(--surface);
  padding: 4px 8px;
  font-size: inherit;
  color: inherit;
}
</style>
