<script setup lang="ts">
import { computed } from 'vue'
import { RouterView, useRoute } from 'vue-router'

import AppShell from '@/components/shell/AppShell.vue'

const route = useRoute()
const chrome = computed(() => route.meta.chrome !== false)
</script>

<template>
  <AppShell v-if="chrome">
    <RouterView />
  </AppShell>
  <RouterView v-else />
</template>
