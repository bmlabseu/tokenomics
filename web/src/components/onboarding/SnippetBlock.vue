<script setup lang="ts">
/* A copyable snippet. Monospace, scrolls in its own box, and never wraps a
 * shell line -- a wrapped `export` that someone pastes half of is a support
 * ticket that looks like a product bug. */
import type { Snippet } from '@/api/types'
import CopyButton from '@/components/ui/CopyButton.vue'

defineProps<{ snippet: Snippet }>()
</script>

<template>
  <figure class="snippet">
    <figcaption>
      <span class="text-sm text-muted">{{ snippet.label }}</span>
      <span class="lang">{{ snippet.language }}</span>
      <CopyButton class="ml-auto" :text="snippet.content" :aria-label="`Copy ${snippet.label}`" />
    </figcaption>
    <pre><code>{{ snippet.content }}</code></pre>
  </figure>
</template>

<style scoped>
.snippet {
  border: 1px solid var(--line);
  border-radius: var(--r-md);
  overflow: hidden;
  background: var(--surface-inset);
}

figcaption {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px 6px 12px;
  border-bottom: 1px solid var(--line);
  background: var(--surface);
}

.lang {
  padding: 1px 5px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  color: var(--ink-faint);
  font-family: var(--ff-mono);
  font-size: var(--fs-xs);
}

pre {
  max-height: 380px;
  overflow: auto;
  padding: 12px;
  font-family: var(--ff-mono);
  font-size: var(--fs-sm);
  line-height: 1.55;
  color: var(--ink);
  tab-size: 2;
}
</style>
