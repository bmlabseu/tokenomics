<script setup lang="ts">
import { RouterLink } from 'vue-router'
</script>

<template>
  <div class="flex min-h-[60dvh] flex-col items-center justify-center gap-2 p-6 text-center">
    <p class="text-3xl text-strong tracking-tight num">404</p>
    <p class="text-sm text-muted">There is no page at this address.</p>
    <RouterLink to="/overview" class="mt-2 text-sm link">Back to overview</RouterLink>
  </div>
</template>

<style scoped>
.link {
  color: var(--accent-quiet);
  text-decoration: underline;
  text-underline-offset: 2px;
}
</style>
