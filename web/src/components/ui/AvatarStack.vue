<script setup lang="ts">
/* The people on one subject, as overlapping faces plus a count for the rest.
 *
 * The count comes from the server's own distinct-developer total, not from the
 * length of the list: the list is capped so a repository with forty people on
 * it does not send forty portraits, and computing "+N" from what happened to
 * arrive would quietly understate it.
 *
 * A team-only policy sends no names at all, so the stack degrades to the bare
 * number -- which is the aggregate that policy does permit. */
import { computed } from 'vue'

import type { RepositoryContributor } from '@/api/types'

import DeveloperAvatar from './DeveloperAvatar.vue'

const props = withDefaults(
  defineProps<{ people: RepositoryContributor[]; total: number; max?: number }>(),
  { max: 3 },
)

const shown = computed(() => props.people.slice(0, props.max))
const rest = computed(() => Math.max(0, props.total - shown.value.length))
const label = computed(() =>
  props.people.length
    ? props.people.map((p) => p.user_email).join(', ')
    : `${props.total} ${props.total === 1 ? 'developer' : 'developers'}`,
)
</script>

<template>
  <span class="flex items-center" :title="label">
    <span
      v-for="person in shown"
      :key="person.developer_id"
      class="-ml-2 inline-flex rounded-full ring-2 ring-surface first:ml-0"
    >
      <DeveloperAvatar :src="person.avatar_url" :email="person.user_email" />
    </span>

    <span
      v-if="rest || !shown.length"
      class="-ml-2 grid h-[22px] min-w-[22px] place-items-center rounded-full bg-inset px-1 text-xs font-semibold text-strong ring-2 ring-surface first:ml-0"
    >
      {{ shown.length ? `+${rest}` : total }}
    </span>
  </span>
</template>
