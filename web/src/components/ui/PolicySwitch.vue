<script setup lang="ts">
/* One data-policy switch, with the reason it cannot be moved.
 *
 * A disabled control that says nothing is worse than no control: the reader
 * concludes the product is broken rather than that they lack the role. So the
 * lock always carries a reason, and the reason is the same sentence the
 * backend would answer with.
 *
 * `locked` is a hint for what to render, never a control. `CanChangePolicy`
 * decides, and it decides again on every request. */
withDefaults(
  defineProps<{
    label: string
    detail: string
    modelValue: boolean
    /** Why this cannot be moved right now. Empty means it can. */
    locked?: string
    busy?: boolean
  }>(),
  { locked: '', busy: false },
)

const emit = defineEmits<{ 'update:modelValue': [boolean] }>()
</script>

<template>
  <label class="switch-row" :class="{ locked: Boolean(locked) }" :title="locked || undefined">
    <input
      type="checkbox"
      class="box"
      :checked="modelValue"
      :disabled="Boolean(locked) || busy"
      @change="emit('update:modelValue', ($event.target as HTMLInputElement).checked)"
    />
    <span class="min-w-0">
      <span class="flex items-center gap-2">
        <span class="text-base text-strong">{{ label }}</span>
        <span v-if="busy" class="text-xs text-faint">saving…</span>
        <span v-else-if="locked" class="lock">Owner only</span>
      </span>
      <span class="mt-0.5 block max-w-prose text-sm text-muted">{{ detail }}</span>
      <span v-if="locked" class="mt-1 block max-w-prose text-sm text-faint">{{ locked }}</span>
    </span>
  </label>
</template>

<style scoped>
.switch-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px 16px;
  cursor: pointer;
}
.switch-row.locked {
  cursor: default;
}
.switch-row:not(.locked):hover {
  background: rgb(var(--surface-inset-rgb) / 0.5);
}

.box {
  flex: none;
  width: 15px;
  height: 15px;
  margin-top: 2px;
  accent-color: var(--accent);
}
.box:disabled {
  opacity: 0.45;
}

.lock {
  padding: 1px 6px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink-muted);
  font-size: var(--fs-xs);
}
</style>
