<script setup lang="ts">
/* Self-serve signup: an account and its first organisation, in one request.
 *
 * `SignupSerializer` (backend/accounts/views.py) asks for `shape` up front
 * rather than inferring it from member count later -- a solo tenant gets
 * `individual` reporting with no group floor, an organisation gets
 * `team_only` with a floor of five, and those postures genuinely disagree.
 * `organisation_name` only matters when `shape` is `'organisation'`; a solo
 * tenant's name is derived from the email address server-side. */
import { computed, nextTick, ref, useTemplateRef } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError, api } from '@/api/client'
import type { SignupResponse, TenantShape } from '@/api/types'
import AppMark from '@/components/shell/AppMark.vue'
import AppButton from '@/components/ui/AppButton.vue'
import { useSessionStore } from '@/stores/session'

const router = useRouter()
const session = useSessionStore()

const email = ref('')
const password = ref('')
const shape = ref<TenantShape>('solo')
const organisationName = ref('')
const busy = ref(false)
const error = ref('')
const alreadyExists = ref(false)

const organisationNameField = useTemplateRef<HTMLInputElement>('organisationNameField')

const canSubmit = computed(
  () => email.value && password.value && (shape.value === 'solo' || organisationName.value),
)

async function chooseOrganisation() {
  shape.value = 'organisation'
  await nextTick()
  organisationNameField.value?.focus()
}

async function submit() {
  error.value = ''
  alreadyExists.value = false
  busy.value = true
  try {
    await api.post<SignupResponse>('/auth/signup', {
      email: email.value,
      password: password.value,
      shape: shape.value,
      organisation_name: shape.value === 'organisation' ? organisationName.value : undefined,
    })
    // Signup logs the account in server-side; this is the SPA catching up on
    // that session, not a separate login step.
    await session.load()
    await router.replace({ name: 'overview' })
  } catch (caught) {
    if (caught instanceof ApiError && caught.status === 409) {
      alreadyExists.value = true
    } else {
      error.value = caught instanceof Error ? caught.message : 'Could not create your account.'
    }
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="page">
    <div class="card">
      <div class="flex items-center gap-2.5">
        <AppMark class="h-6 w-6" />
        <span class="text-lg font-medium text-strong tracking-tight">Tokenomics</span>
      </div>

      <h1 class="mt-6 text-xl">Create your account</h1>
      <p class="mt-1 text-sm text-muted">What your AI coding agents cost, and who spent it.</p>

      <form class="mt-6" @submit.prevent="submit">
        <label class="label" for="email">Work email</label>
        <input
          id="email"
          v-model="email"
          type="email"
          class="field"
          autocomplete="username"
          autofocus
          required
          placeholder="you@company.com"
        />

        <label class="label mt-4" for="password">Password</label>
        <input
          id="password"
          v-model="password"
          type="password"
          class="field"
          autocomplete="new-password"
          required
        />

        <fieldset class="mt-4">
          <legend class="label">This account is for</legend>
          <div class="flex flex-col gap-2">
            <label class="shape-option">
              <input v-model="shape" type="radio" value="solo" name="shape" />
              <span>Just me</span>
            </label>
            <label class="shape-option">
              <input
                v-model="shape"
                type="radio"
                value="organisation"
                name="shape"
                @change="chooseOrganisation"
              />
              <span>My team or company</span>
            </label>
          </div>
        </fieldset>

        <template v-if="shape === 'organisation'">
          <label class="label mt-4" for="organisation-name">Organisation name</label>
          <input
            id="organisation-name"
            ref="organisationNameField"
            v-model="organisationName"
            type="text"
            class="field"
            required
            placeholder="Acme, Inc."
          />
        </template>

        <AppButton
          class="mt-5 w-full"
          variant="primary"
          size="md"
          type="submit"
          :disabled="!canSubmit"
          :loading="busy"
        >
          Create account
        </AppButton>
      </form>

      <p v-if="alreadyExists" class="mt-4 text-sm text-critical" role="alert">
        An account with that email already exists —
        <RouterLink :to="{ name: 'login' }" class="link">sign in</RouterLink>
        instead.
      </p>
      <p v-else-if="error" class="mt-4 text-sm text-critical" role="alert">{{ error }}</p>

      <p class="mt-6 text-center text-sm text-muted">
        Already have an account?
        <RouterLink :to="{ name: 'login' }" class="link">Sign in</RouterLink>
      </p>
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
  max-width: 400px;
  padding: 28px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-lg);
  box-shadow: var(--elev-2);
}

.label {
  display: block;
  margin-bottom: 5px;
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  font-weight: 500;
}

.field {
  width: 100%;
  height: var(--control-h-lg);
  padding: 0 10px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink-strong);
  font-size: var(--fs-md);
}
.field::placeholder {
  color: var(--ink-faint);
}

.shape-option {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: var(--fs-base);
  color: var(--ink);
}

.link {
  color: var(--accent);
  font-weight: 500;
}
.link:hover {
  text-decoration: underline;
}
</style>
