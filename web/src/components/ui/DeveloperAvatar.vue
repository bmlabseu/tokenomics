<script setup lang="ts">
/* A developer's face, or the initials we can derive without one.
 *
 * The initials path is the normal one, not a degraded one: we never resolve a
 * portrait from the VCS provider, because asking GitHub for someone's avatar
 * tells GitHub who appears on this dashboard. A portrait exists only when the
 * organisation supplied it, so most deployments render initials for everyone
 * and that has to look deliberate rather than broken. */
import { computed } from 'vue'

const props = withDefaults(defineProps<{ src?: string; email?: string; size?: number }>(), {
  src: '',
  email: '',
  size: 22,
})

const box = computed(() => ({ width: `${props.size}px`, height: `${props.size}px` }))

const initials = computed(() => {
  const handle = props.email.split('@')[0] ?? ''
  const parts = handle.split(/[._-]+/).filter(Boolean)
  if (!parts.length) return '?'
  return (parts[0]!.charAt(0) + (parts[1]?.charAt(0) ?? '')).toUpperCase()
})
</script>

<template>
  <img
    v-if="src"
    :src="src"
    :style="box"
    alt=""
    loading="lazy"
    decoding="async"
    class="shrink-0 rounded-full object-cover ring-1 ring-line"
  />
  <span
    v-else
    :style="box"
    aria-hidden="true"
    class="grid shrink-0 place-items-center rounded-full bg-inset text-xs font-semibold text-strong ring-1 ring-line"
  >
    {{ initials }}
  </span>
</template>
