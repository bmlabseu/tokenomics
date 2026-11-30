<script setup lang="ts">
/* Two-factor authentication and active sessions -- account-level, not
 * tenant-scoped, but it lives in Settings because that is where a member
 * already looks for "things about my access". Self-contained, like the
 * other settings panels: it runs its own queries. */
import { computed, ref } from 'vue'

import { ApiError } from '@/api/client'
import {
  useActivateTotp,
  useChangePassword,
  useDeactivateTotp,
  useMfaStatus,
  useRevokeSession,
  useSessions,
} from '@/api/queries'
import AppButton from '@/components/ui/AppButton.vue'
import CopyButton from '@/components/ui/CopyButton.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp } from '@/lib/format'

// -- TOTP ----------------------------------------------------------------------

const mfaQuery = useMfaStatus()
const activate = useActivateTotp()
const deactivate = useDeactivateTotp()

const provisioning = ref<{ secret: string; otpauth_url: string } | null>(null)
const confirmCode = ref('')
const totpError = ref('')

function beginEnrollment() {
  totpError.value = ''
  activate.mutate(undefined, {
    onSuccess: (result) => {
      if (!result.enabled && result.secret && result.otpauth_url) {
        provisioning.value = { secret: result.secret, otpauth_url: result.otpauth_url }
      }
    },
    onError: (error) => {
      totpError.value =
        error instanceof ApiError
          ? (error.body.detail ?? 'Could not start enrolment.')
          : 'Could not start enrolment.'
    },
  })
}

function confirmEnrollment() {
  totpError.value = ''
  activate.mutate(confirmCode.value, {
    onSuccess: (result) => {
      if (result.enabled) {
        provisioning.value = null
        confirmCode.value = ''
      }
    },
    onError: () => {
      totpError.value = 'That code did not match. Try again.'
    },
  })
}

function turnOff() {
  deactivate.mutate(undefined, {
    onSuccess: () => {
      provisioning.value = null
    },
  })
}

// -- password --------------------------------------------------------------

const currentPassword = ref('')
const newPassword = ref('')
const passwordError = ref('')
const passwordChanged = ref(false)
const changePassword = useChangePassword()

function submitPasswordChange() {
  passwordError.value = ''
  passwordChanged.value = false
  changePassword.mutate(
    { current_password: currentPassword.value, new_password: newPassword.value },
    {
      onSuccess: () => {
        currentPassword.value = ''
        newPassword.value = ''
        passwordChanged.value = true
      },
      onError: (error) => {
        passwordError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not change the password.')
            : 'Could not change the password.'
      },
    },
  )
}

// -- sessions ----------------------------------------------------------------

const sessionsQuery = useSessions()
const revokeSession = useRevokeSession()
const rows = computed(() => sessionsQuery.data.value?.sessions ?? [])
</script>

<template>
  <div class="flex flex-col gap-8">
    <section>
      <h3 class="section-title">Two-factor authentication</h3>
      <StateBlock :status="mfaQuery.status.value" :error="mfaQuery.error.value">
        <div v-if="mfaQuery.data.value">
          <p v-if="mfaQuery.data.value.totp_enabled" class="text-sm text-muted">
            An authenticator app is protecting sign-in on this account.
          </p>
          <p v-else class="text-sm text-muted">
            No second factor is enrolled. Anyone with your password can sign in.
          </p>

          <AppButton
            v-if="mfaQuery.data.value.totp_enabled"
            class="mt-3"
            variant="secondary"
            :loading="deactivate.isPending.value"
            @click="turnOff"
          >
            Turn off two-factor authentication
          </AppButton>

          <template v-else>
            <AppButton
              v-if="!provisioning"
              class="mt-3"
              :loading="activate.isPending.value"
              @click="beginEnrollment"
            >
              Set up two-factor authentication
            </AppButton>

            <div v-else class="mt-3 flex flex-col gap-3">
              <p class="text-sm text-muted">
                Add this key to your authenticator app (Google Authenticator, 1Password, Authy).
                There is no QR code here -- every authenticator app also accepts pasting the URI
                below directly, and rendering one as an image would mean pulling in a QR-encoding
                dependency this build does not otherwise need.
              </p>
              <div class="flex items-center gap-2">
                <code class="mono secret">{{ provisioning.secret }}</code>
                <CopyButton :text="provisioning.secret" label="Copy secret" />
              </div>
              <div class="flex items-center gap-2">
                <code class="mono secret truncate">{{ provisioning.otpauth_url }}</code>
                <CopyButton :text="provisioning.otpauth_url" label="Copy URI" />
              </div>

              <form class="flex items-end gap-3" @submit.prevent="confirmEnrollment">
                <div>
                  <label class="label" for="totp-confirm">Enter the 6-digit code</label>
                  <input
                    id="totp-confirm"
                    v-model="confirmCode"
                    type="text"
                    inputmode="numeric"
                    class="field"
                    required
                  />
                </div>
                <AppButton type="submit" :loading="activate.isPending.value">Confirm</AppButton>
              </form>
            </div>
          </template>
          <p v-if="totpError" class="mt-2 text-sm text-critical" role="alert">{{ totpError }}</p>
        </div>
      </StateBlock>
    </section>

    <section>
      <h3 class="section-title">Password</h3>
      <form class="mt-3 flex flex-wrap items-end gap-3" @submit.prevent="submitPasswordChange">
        <div>
          <label class="label" for="current-password">Current password</label>
          <input
            id="current-password"
            v-model="currentPassword"
            type="password"
            class="field"
            autocomplete="current-password"
            required
          />
        </div>
        <div>
          <label class="label" for="new-password">New password</label>
          <input
            id="new-password"
            v-model="newPassword"
            type="password"
            class="field"
            autocomplete="new-password"
            required
          />
        </div>
        <AppButton type="submit" :loading="changePassword.isPending.value">
          Change password
        </AppButton>
      </form>
      <p v-if="passwordError" class="mt-2 text-sm text-critical" role="alert">
        {{ passwordError }}
      </p>
      <p v-if="passwordChanged" class="mt-2 text-sm text-muted">
        Password changed. Every other session on this account has been signed out.
      </p>
    </section>

    <section>
      <h3 class="section-title">Active sessions</h3>
      <StateBlock
        :status="sessionsQuery.status.value"
        :error="sessionsQuery.error.value"
        :empty="rows.length === 0"
        empty-title="No active sessions"
      >
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-muted">
              <th class="th">Device</th>
              <th class="th">Started</th>
              <th class="th">Last active</th>
              <th class="th"></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in rows" :key="row.id" class="row">
              <td class="td">
                {{ row.user_agent || 'Unknown device' }}
                <span v-if="row.current" class="text-faint"> · this device</span>
              </td>
              <td class="td text-faint">{{ formatTimestamp(row.created_at) }}</td>
              <td class="td text-faint">{{ formatTimestamp(row.last_seen_at) }}</td>
              <td class="td">
                <AppButton
                  variant="secondary"
                  size="sm"
                  :loading="revokeSession.isPending.value"
                  @click="revokeSession.mutate(row.id)"
                >
                  {{ row.current ? 'Sign out' : 'Revoke' }}
                </AppButton>
              </td>
            </tr>
          </tbody>
        </table>
      </StateBlock>
    </section>
  </div>
</template>

<style scoped>
.section-title {
  font-size: var(--fs-md);
  font-weight: 600;
}

.label {
  display: block;
  margin-bottom: 4px;
  font-size: var(--fs-xs);
  color: var(--ink-muted);
}

.field {
  padding: 6px 10px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
}

.secret {
  padding: 4px 8px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  font-size: var(--fs-sm);
  max-width: 320px;
}

.th {
  height: 26px;
  padding: 0 10px;
  font-weight: 500;
  border-bottom: 1px solid var(--line);
}

.row:hover {
  background: rgb(var(--surface-inset-rgb) / 0.7);
}

.td {
  padding: 8px 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.6);
  vertical-align: top;
}
</style>
