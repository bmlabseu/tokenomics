<script setup lang="ts">
/* Redeems an invitation token for the signed-in user.
 *
 * Reaching this screen at all means the router guard already required a
 * session -- an unauthenticated visitor was sent to `/login?next=...` and
 * lands back here after signing in or signing up. From here it is one POST:
 * `AcceptInvitationView` (backend/onboarding/views.py) does the email-match
 * and single-use checks, and hands back the tenant the token was for. */
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { ApiError, api } from '@/api/client'
import type { AcceptInvitationResponse } from '@/api/types'
import AppMark from '@/components/shell/AppMark.vue'
import AppButton from '@/components/ui/AppButton.vue'
import { useSessionStore } from '@/stores/session'

const route = useRoute()
const router = useRouter()
const session = useSessionStore()

type Status = 'working' | 'error'

const status = ref<Status>('working')
const detail = ref('')

function tokenFromQuery(): string {
  const raw = route.query.token
  const value = Array.isArray(raw) ? raw[0] : raw
  return typeof value === 'string' ? value : ''
}

async function accept() {
  status.value = 'working'
  detail.value = ''

  const token = tokenFromQuery()
  if (!token) {
    status.value = 'error'
    detail.value = 'This invitation link is missing its token.'
    return
  }

  try {
    const accepted = await api.post<AcceptInvitationResponse>('/invitations/accept', { token })
    await session.load()
    await router.replace({ name: 'overview', query: { org: accepted.tenant.slug } })
  } catch (caught) {
    status.value = 'error'
    detail.value =
      caught instanceof ApiError
        ? (caught.body.detail ?? 'This invitation could not be accepted.')
        : 'This invitation could not be accepted.'
  }
}

onMounted(accept)
</script>

<template>
  <div class="page">
    <div class="card">
      <div class="flex items-center gap-2.5">
        <AppMark class="h-6 w-6" />
        <span class="text-lg font-medium text-strong tracking-tight">Tokenomics</span>
      </div>

      <template v-if="status === 'working'">
        <h1 class="mt-6 text-xl">Joining the organisation…</h1>
        <p class="mt-1 text-sm text-muted">Just a moment.</p>
      </template>

      <template v-else>
        <h1 class="mt-6 text-xl">Couldn't accept that invitation</h1>
        <p class="mt-1 text-sm text-critical" role="alert">{{ detail }}</p>
        <AppButton class="mt-5 w-full" variant="secondary" size="md" @click="accept">
          Try again
        </AppButton>
        <p class="mt-4 text-center text-sm text-muted">
          <RouterLink :to="{ name: 'overview' }" class="link">Go to your dashboard</RouterLink>
        </p>
      </template>
    </div>
  </div>
</template>

<style scoped>
.page {
  min-height: 100dvh;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--backdrop-glow), var(--canvas);
}

.card {
  width: 100%;
  max-width: 372px;
  padding: 28px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-lg);
  box-shadow: var(--elev-2);
}

.link {
  color: var(--accent);
  font-weight: 500;
}
.link:hover {
  text-decoration: underline;
}
</style>
