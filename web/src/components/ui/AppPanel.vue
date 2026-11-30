<script setup lang="ts">
/* A surface with an optional header rail. Depth is a hairline plus a surface
 * step, not a shadow -- on dark, a shadow reads as smudge. */
defineProps<{ title?: string; subtitle?: string; flush?: boolean }>()
</script>

<template>
  <section class="panel">
    <header v-if="title || $slots.actions" class="rail">
      <div class="min-w-0">
        <h2 v-if="title" class="text-md leading-tight">{{ title }}</h2>
        <p v-if="subtitle" class="mt-0.5 text-sm text-muted">{{ subtitle }}</p>
      </div>
      <div class="flex flex-none items-center gap-2">
        <slot name="actions" />
      </div>
    </header>
    <!-- Scrolls sideways rather than clipping: the panel itself hides overflow
         for its rounded corners, so a table wider than the panel used to lose
         its last columns with no way to reach them. -->
    <div class="overflow-x-auto" :class="flush ? '' : 'p-4'">
      <slot />
    </div>
  </section>
</template>

<style scoped>
.panel {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-lg);
  box-shadow: var(--elev-1);
  overflow: hidden;
}

.rail {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--line);
  background: transparent;
}
</style>
