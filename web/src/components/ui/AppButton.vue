<script setup lang="ts">
/* Buttons. Four variants, one height scale, no gradients. */
withDefaults(
  defineProps<{
    variant?: 'primary' | 'secondary' | 'ghost' | 'danger'
    size?: 'sm' | 'md'
    type?: 'button' | 'submit'
    disabled?: boolean
    loading?: boolean
  }>(),
  { variant: 'secondary', size: 'sm', type: 'button', disabled: false, loading: false },
)
</script>

<template>
  <button
    :type="type"
    :disabled="disabled || loading"
    class="btn"
    :class="[`btn-${variant}`, size === 'md' ? 'btn-md' : 'btn-sm']"
  >
    <span v-if="loading" class="spinner" aria-hidden="true" />
    <slot />
  </button>
</template>

<style scoped>
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  border-radius: var(--r-md);
  font-weight: 500;
  white-space: nowrap;
  transition:
    background-color 100ms ease,
    color 100ms ease,
    border-color 100ms ease;
}
.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.btn-sm {
  height: var(--control-h);
  padding: 0 10px;
  font-size: var(--fs-base);
}
.btn-md {
  height: var(--control-h-lg);
  padding: 0 14px;
  font-size: var(--fs-md);
}

.btn-primary {
  background: var(--accent);
  color: var(--accent-ink);
}
.btn-primary:hover:not(:disabled) {
  background: var(--accent-hover);
}

.btn-secondary {
  background: var(--surface);
  color: var(--ink);
  box-shadow: inset 0 0 0 1px var(--line-strong);
}
.btn-secondary:hover:not(:disabled) {
  background: var(--surface-raised);
  color: var(--ink-strong);
}

.btn-ghost {
  background: transparent;
  color: var(--ink-muted);
}
.btn-ghost:hover:not(:disabled) {
  background: var(--surface-raised);
  color: var(--ink-strong);
}

.btn-danger {
  background: transparent;
  color: var(--critical);
  box-shadow: inset 0 0 0 1px rgb(var(--critical-rgb) / 0.4);
}
.btn-danger:hover:not(:disabled) {
  background: rgb(var(--critical-rgb) / 0.1);
}

.spinner {
  width: 11px;
  height: 11px;
  border: 1.5px solid currentColor;
  border-top-color: transparent;
  border-radius: 50%;
  animation: spin 620ms linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
