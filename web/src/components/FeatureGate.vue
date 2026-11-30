<script setup lang="ts">
/* Consolidates every ad hoc `session.hasFeature(...)` check into one place.
 *
 * `<FeatureGate name="organizations:audit-log">` renders its default slot
 * when the flag resolves true, and otherwise a locked panel -- overridable
 * with a `#locked` slot for a caller that needs its own copy (AuditLog.vue
 * and SettingsView.vue's read-API-keys panel both do, to keep their exact
 * existing wording).
 *
 * `/api/v1/me`'s `plugin_features` is what lets the default locked panel
 * distinguish "not entitled" (an upgrade this deployment could actually
 * sell) from "no plugin installed provides this at all" -- showing "Available
 * on Tokenomics Cloud" for a flag no installed plugin will ever grant would be
 * actively misleading, per docs/commercial-model.md's own framing. */
import { computed } from 'vue'

import { useSessionStore } from '@/stores/session'

const props = withDefaults(
  defineProps<{
    name: string
    /** Human title for the default locked panel. Falls back to a prettified
     *  version of the flag's last segment ('organizations:sso' -> 'Sso'). */
    title?: string
  }>(),
  { title: undefined },
)

const session = useSessionStore()

const enabled = computed(() => session.hasFeature(props.name))

const pluginInstalled = computed(() => (session.me?.plugin_features ?? []).includes(props.name))

const displayTitle = computed(() => {
  if (props.title) return props.title
  const segment = props.name.split(':').at(-1) ?? props.name
  return segment.charAt(0).toUpperCase() + segment.slice(1).replaceAll('-', ' ')
})
</script>

<template>
  <slot v-if="enabled" />
  <div v-else class="locked">
    <slot name="locked">
      <div class="locked-default">
        <span class="locked-title">{{ displayTitle }}</span>
        <span class="locked-copy">
          {{ pluginInstalled ? 'Not included on this plan.' : 'Available on Tokenomics Cloud.' }}
        </span>
        <a
          v-if="!pluginInstalled"
          href="https://tokenomics.example/pricing"
          target="_blank"
          rel="noopener"
          class="locked-link"
        >
          Learn more
        </a>
      </div>
    </slot>
  </div>
</template>

<style scoped>
.locked-default {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
}

.locked-title {
  font-weight: 500;
  color: var(--ink);
}

.locked-link {
  margin-left: auto;
  color: var(--accent);
  font-weight: 500;
}
.locked-link:hover {
  text-decoration: underline;
}
</style>
