<script setup lang="ts">
/* Copy to clipboard, with a fallback for the non-secure origins a self-hosted
 * install often runs on -- `navigator.clipboard` is undefined over plain HTTP,
 * and onboarding is exactly where that would strand someone. */
import { ref } from 'vue'

// `ariaLabel` names what is copied for a screen reader when the visible label
// stays a short "Copy" beside a titled block.
const props = defineProps<{ text: string; label?: string; ariaLabel?: string }>()

const copied = ref(false)
const failed = ref(false)
let timer: ReturnType<typeof setTimeout> | undefined

async function copy() {
  failed.value = false
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(props.text)
    } else {
      const area = document.createElement('textarea')
      area.value = props.text
      area.setAttribute('readonly', '')
      area.style.position = 'fixed'
      area.style.opacity = '0'
      document.body.appendChild(area)
      area.select()
      document.execCommand('copy')
      document.body.removeChild(area)
    }
    copied.value = true
  } catch {
    failed.value = true
  }
  clearTimeout(timer)
  timer = setTimeout(() => {
    copied.value = false
    failed.value = false
  }, 1800)
}
</script>

<template>
  <button
    type="button"
    class="copy"
    :aria-label="ariaLabel ?? label ?? 'Copy to clipboard'"
    @click="copy"
  >
    <span v-if="copied">Copied</span>
    <span v-else-if="failed">Select and copy</span>
    <span v-else>{{ label ?? 'Copy' }}</span>
  </button>
</template>

<style scoped>
.copy {
  height: 24px;
  padding: 0 8px;
  border-radius: var(--r-sm);
  background: var(--surface-raised);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  font-weight: 500;
}
.copy:hover {
  color: var(--ink-strong);
  box-shadow: inset 0 0 0 1px var(--line-strong);
}
</style>
