<script setup lang="ts">
/* Title, organisation, and the date range every screen shares. */
import DateRangeControl from '@/components/ui/DateRangeControl.vue'

defineProps<{ title: string; subtitle?: string; org?: string; showRange?: boolean }>()
</script>

<template>
  <header class="head">
    <div class="min-w-0">
      <p v-if="org" class="text-xs uppercase tracking-[0.09em] text-faint">{{ org }}</p>
      <h1 class="text-2xl leading-tight">{{ title }}</h1>
      <p v-if="subtitle" class="mt-1 max-w-2xl text-sm text-muted">{{ subtitle }}</p>
    </div>
    <div class="flex flex-none items-center gap-3">
      <slot name="actions" />
      <DateRangeControl v-if="showRange !== false" />
    </div>
  </header>
</template>

<style scoped>
.head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  padding: 28px 24px 4px;
}
</style>
