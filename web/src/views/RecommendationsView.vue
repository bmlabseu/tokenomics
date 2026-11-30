<script setup lang="ts">
/* Cost recommendations: the full list, no date range in the header --
 * findings persist across evaluations rather than being windowed the way a
 * chart is, so `showRange` is off (PageHeader's default range control would
 * imply a filter this view does not apply). */
import PageHeader from '@/components/shell/PageHeader.vue'
import RecommendationsPanel from '@/components/RecommendationsPanel.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import { useTenant } from '@/lib/useTenant'

const { slug, name } = useTenant()
</script>

<template>
  <div>
    <PageHeader
      title="Recommendations"
      :org="name"
      :show-range="false"
      subtitle="Cost signals detected in your own usage, and whether the ones acted on actually saved money."
    />

    <div class="p-6">
      <AppPanel flush>
        <div class="p-4">
          <RecommendationsPanel :slug="slug" />
        </div>
      </AppPanel>
    </div>
  </div>
</template>
