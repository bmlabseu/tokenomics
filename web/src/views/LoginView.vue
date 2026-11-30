<script setup lang="ts">
/* Identifier-first sign-in.
 *
 * Ask for the address, post it, and let the answer decide what to show next.
 * One page then serves a solo user with a password and a 2,000-seat enterprise
 * that must land on its own IdP -- and, critically, the enterprise user never
 * sees a password box they are not allowed to use.
 *
 * `/realm` and `/login` are both routed at `accounts/urls.py`. `resolve_realm()`
 * in `accounts/auth_registry.py` (a stub in the open build -- every plugin
 * provider registers in, none ship here) is what answers `/realm`, so a real
 * deployment with no identity plugins installed still degrades cleanly to the
 * local-password branch below rather than 404ing. */
import { computed, nextTick, ref, useTemplateRef } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { ApiError, api } from '@/api/client'
import type { LoginResponse, RealmResponse } from '@/api/types'
import AppMark from '@/components/shell/AppMark.vue'
import AppButton from '@/components/ui/AppButton.vue'
import { useSessionStore } from '@/stores/session'

const route = useRoute()
const router = useRouter()
const session = useSessionStore()

// 'mfa': the password checked out, but `LoginView` (the backend one) parked
// the sign-in at `{mfa_required: true}` -- see accounts.views.LoginView's own
// docstring on why the session is not authenticated yet at that point.
type Stage = 'identify' | 'password' | 'sso' | 'mfa'

const stage = ref<Stage>('identify')
const email = ref('')
const password = ref('')
const code = ref('')
const realm = ref<RealmResponse | null>(null)
const busy = ref(false)
const error = ref('')

const codeField = useTemplateRef<HTMLInputElement>('codeField')

const passwordField = useTemplateRef<HTMLInputElement>('passwordField')

const SOCIAL_LABELS: Record<string, string> = {
  google: 'Google',
  github: 'GitHub',
  gitlab: 'GitLab',
  microsoft: 'Microsoft',
  okta: 'Okta',
}

const socials = computed(() =>
  (realm.value?.social ?? []).map((key) => ({
    key,
    label: SOCIAL_LABELS[key] ?? key.replace(/^\w/, (c) => c.toUpperCase()),
    // django-allauth is mounted at /accounts/, outside the JSON API.
    href: `/accounts/${key}/login/?process=login`,
  })),
)

const nextPath = computed(() => {
  const raw = route.query.next
  const value = Array.isArray(raw) ? raw[0] : raw
  // Only same-site relative paths: an open redirect on a login page is how a
  // credential-phishing flow gets its legitimate-looking first hop.
  return typeof value === 'string' && /^\/(?!\/)/.test(value) ? value : '/overview'
})

async function identify() {
  error.value = ''
  busy.value = true
  try {
    realm.value = await api.post<RealmResponse>('/auth/realm', { email: email.value })
  } catch (caught) {
    if (caught instanceof ApiError && caught.isMissing) {
      // Endpoint not deployed. The open build has local accounts only, so
      // password is the honest fallback rather than an error.
      realm.value = { method: 'password', tenant: null, social: [] }
    } else {
      error.value = caught instanceof Error ? caught.message : 'Could not check that address.'
      busy.value = false
      return
    }
  }

  busy.value = false
  if (realm.value.method === 'sso' && !realm.value.password_allowed) {
    stage.value = 'sso'
    return
  }
  stage.value = realm.value.method === 'sso' ? 'sso' : 'password'
  await nextTick()
  passwordField.value?.focus()
}

async function submitPassword() {
  error.value = ''
  busy.value = true
  try {
    const response = await api.post<LoginResponse>('/auth/login', {
      email: email.value,
      password: password.value,
    })
    if ('mfa_required' in response) {
      stage.value = 'mfa'
      busy.value = false
      await nextTick()
      codeField.value?.focus()
      return
    }
    await session.load()
    await router.replace(nextPath.value)
  } catch (caught) {
    error.value =
      caught instanceof ApiError && caught.status === 429
        ? ((caught.body as { detail?: string }).detail ?? 'Too many attempts. Try again later.')
        : caught instanceof ApiError && caught.status === 400
          ? 'That email and password do not match an account.'
          : caught instanceof Error
            ? caught.message
            : 'Sign-in failed.'
  } finally {
    busy.value = false
  }
}

async function submitMfaCode() {
  error.value = ''
  busy.value = true
  try {
    await api.post('/auth/mfa/verify', { code: code.value })
    await session.load()
    await router.replace(nextPath.value)
  } catch (caught) {
    error.value =
      caught instanceof ApiError && caught.status === 400
        ? 'That code is not valid.'
        : caught instanceof Error
          ? caught.message
          : 'Sign-in failed.'
  } finally {
    busy.value = false
  }
}

function editEmail() {
  stage.value = 'identify'
  password.value = ''
  code.value = ''
  error.value = ''
}
</script>

<template>
  <div class="page">
    <div class="card">
      <div class="flex items-center gap-2.5">
        <AppMark class="h-6 w-6" />
        <span class="text-lg font-medium text-strong tracking-tight">Tokenomics</span>
      </div>

      <h1 class="mt-6 text-xl">Sign in</h1>
      <p class="mt-1 text-sm text-muted">What your AI coding agents cost, and who spent it.</p>

      <!-- Stage 1: the address, and nothing else. -->
      <form v-if="stage === 'identify'" class="mt-6" @submit.prevent="identify">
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
        <AppButton class="mt-3 w-full" variant="primary" size="md" type="submit" :loading="busy">
          Continue
        </AppButton>
      </form>

      <!-- Stage 2a: local or social. -->
      <form v-else-if="stage === 'password'" class="mt-6" @submit.prevent="submitPassword">
        <button type="button" class="identity" @click="editEmail">
          <span class="truncate">{{ email }}</span>
          <span class="text-faint">Change</span>
        </button>

        <label class="label mt-4" for="password">Password</label>
        <input
          id="password"
          ref="passwordField"
          v-model="password"
          type="password"
          class="field"
          autocomplete="current-password"
          required
        />
        <AppButton class="mt-3 w-full" variant="primary" size="md" type="submit" :loading="busy">
          Sign in
        </AppButton>

        <template v-if="socials.length">
          <div class="divider"><span>or</span></div>
          <a v-for="social in socials" :key="social.key" :href="social.href" class="social">
            Continue with {{ social.label }}
          </a>
        </template>
      </form>

      <!-- Stage 3: the password checked out; a TOTP code is required to
           actually finish signing in. -->
      <form v-else-if="stage === 'mfa'" class="mt-6" @submit.prevent="submitMfaCode">
        <p class="text-sm text-muted">Enter the 6-digit code from your authenticator app.</p>
        <label class="label mt-4" for="mfa-code">Authentication code</label>
        <input
          id="mfa-code"
          ref="codeField"
          v-model="code"
          type="text"
          inputmode="numeric"
          autocomplete="one-time-code"
          class="field"
          required
        />
        <AppButton class="mt-3 w-full" variant="primary" size="md" type="submit" :loading="busy">
          Verify
        </AppButton>
        <button
          type="button"
          class="mt-3 w-full text-sm text-muted hover:text-strong"
          @click="editEmail"
        >
          Back to sign-in
        </button>
      </form>

      <!-- Stage 2b: home realm found. -->
      <div v-else class="mt-6">
        <button type="button" class="identity" @click="editEmail">
          <span class="truncate">{{ email }}</span>
          <span class="text-faint">Change</span>
        </button>

        <p class="mt-4 text-sm text-muted">
          {{ realm?.tenant ?? 'Your organisation' }} signs in through its own identity provider.
        </p>
        <a :href="realm?.start_url ?? '#'" class="sso-btn">
          Continue with {{ realm?.provider ?? 'single sign-on' }}
        </a>
        <button
          v-if="realm?.password_allowed"
          type="button"
          class="mt-3 w-full text-sm text-muted hover:text-strong"
          @click="stage = 'password'"
        >
          Use a password instead
        </button>
      </div>

      <p v-if="error" class="mt-4 text-sm text-critical" role="alert">{{ error }}</p>

      <!-- Distinct from a bad password: the API being down must not read as a
           rejected credential. -->
      <p v-else-if="session.error" class="mt-4 text-sm text-severe" role="alert">
        Could not reach the Tokenomics API. Sign-in will fail until it is back.
      </p>

      <p class="mt-6 text-center text-sm text-muted">
        New here?
        <RouterLink :to="{ name: 'signup' }" class="link">Create an organisation</RouterLink>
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
  max-width: 372px;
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

.identity {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  height: var(--control-h-lg);
  padding: 0 10px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink);
  font-size: var(--fs-base);
}
.identity:hover {
  box-shadow: inset 0 0 0 1px var(--line-strong);
}

.divider {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 18px 0 12px;
  color: var(--ink-faint);
  font-size: var(--fs-sm);
}
.divider::before,
.divider::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--line);
}

.social,
.sso-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  height: var(--control-h-lg);
  margin-top: 8px;
  border-radius: var(--r-sm);
  font-size: var(--fs-md);
  font-weight: 500;
}

.social {
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
}
.social:hover {
  background: var(--surface-raised);
  color: var(--ink-strong);
}

.sso-btn {
  margin-top: 12px;
  background: var(--accent);
  color: var(--accent-ink);
}
.sso-btn:hover {
  background: var(--accent-hover);
}

.link {
  color: var(--accent);
  font-weight: 500;
}
.link:hover {
  text-decoration: underline;
}
</style>
