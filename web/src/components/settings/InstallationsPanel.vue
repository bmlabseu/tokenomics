<script setup lang="ts">
/* Connect a code host, and manage what is already connected.
 *
 * Self-contained, like AuditLog: it runs its own queries so `SettingsView`
 * just drops it into a panel. GitHub is a redirect flow (`window.open` on the
 * App's install screen); GitLab is the same shape but through OAuth; Bitbucket
 * has no install flow that fits, so the form *is* the flow -- a workspace
 * slug, a username and an app password, probed by the backend before it is
 * ever saved. */
import { computed, ref } from 'vue'

import { ApiError } from '@/api/client'
import {
  useCreateInstallation,
  useDeleteInstallation,
  useInstallations,
  useInstallStart,
  useRotateWebhookSecret,
} from '@/api/queries'
import type { Installation, VcsProvider } from '@/api/types'
import AppButton from '@/components/ui/AppButton.vue'
import CopyButton from '@/components/ui/CopyButton.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp } from '@/lib/format'

const props = defineProps<{ slug: string }>()

const slug = computed(() => props.slug)
const query = useInstallations(slug)
const createInstallation = useCreateInstallation(slug)
const deleteInstallation = useDeleteInstallation(slug)
const rotateSecret = useRotateWebhookSecret(slug)
const installStart = useInstallStart(slug)

const rows = computed(() => query.data.value?.installations ?? [])

const PROVIDER_LABEL: Record<VcsProvider, string> = {
  github: 'GitHub',
  gitlab: 'GitLab',
  bitbucket: 'Bitbucket',
}

// -- GitHub / GitLab: open the provider's own screen in a new tab -----------

const startError = ref('')

function connect(provider: 'github' | 'gitlab') {
  startError.value = ''
  installStart.mutate(provider, {
    onSuccess: (data) => {
      window.open(data.url, '_blank', 'noopener')
    },
    onError: (error) => {
      startError.value =
        error instanceof ApiError
          ? (error.body.detail ?? 'Could not start the connection.')
          : 'Could not start the connection.'
    },
  })
}

// -- Bitbucket: the form is the flow -----------------------------------------

const bbWorkspace = ref('')
const bbUsername = ref('')
const bbAppPassword = ref('')
const bbError = ref('')

function connectBitbucket() {
  bbError.value = ''
  createInstallation.mutate(
    {
      provider: 'bitbucket',
      external_id: bbWorkspace.value.trim(),
      credentials: `${bbUsername.value.trim()}:${bbAppPassword.value.trim()}`,
    },
    {
      onSuccess: (data) => {
        justCreated.value = data
        bbWorkspace.value = ''
        bbUsername.value = ''
        bbAppPassword.value = ''
      },
      onError: (error) => {
        bbError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not connect Bitbucket.')
            : 'Could not connect Bitbucket.'
      },
    },
  )
}

// -- the secret, shown exactly once, from either create or rotate -----------

const justCreated = ref<{ webhook_secret: string | null; webhook_url: string } | null>(null)
const rotated = ref<{ id: number; secret: string } | null>(null)

function rotate(installation: Installation) {
  rotateSecret.mutate(installation.id, {
    onSuccess: (data) => {
      rotated.value = { id: installation.id, secret: data.webhook_secret }
      justCreated.value = null
    },
  })
}

// -- remove: an inline two-step button, never window.confirm() --------------

const pendingRemoval = ref<number | null>(null)

function removeRow(installation: Installation) {
  if (pendingRemoval.value !== installation.id) {
    pendingRemoval.value = installation.id
    return
  }
  pendingRemoval.value = null
  deleteInstallation.mutate(installation.id)
}
</script>

<template>
  <div class="flex flex-col gap-4">
    <div class="flex flex-wrap gap-2">
      <AppButton :loading="installStart.isPending.value" @click="connect('github')">
        Connect GitHub
      </AppButton>
      <AppButton :loading="installStart.isPending.value" @click="connect('gitlab')">
        Connect GitLab
      </AppButton>
    </div>
    <p v-if="startError" class="text-sm text-critical" role="alert">{{ startError }}</p>

    <form class="bitbucket-form" @submit.prevent="connectBitbucket">
      <p class="text-sm text-muted">Connect a Bitbucket workspace with an app password.</p>
      <div class="mt-2 flex flex-wrap items-end gap-3">
        <div>
          <label class="label" for="bb-workspace">Workspace</label>
          <input id="bb-workspace" v-model="bbWorkspace" type="text" class="field" required />
        </div>
        <div>
          <label class="label" for="bb-username">Username</label>
          <input id="bb-username" v-model="bbUsername" type="text" class="field" required />
        </div>
        <div>
          <label class="label" for="bb-app-password">App password</label>
          <input
            id="bb-app-password"
            v-model="bbAppPassword"
            type="password"
            class="field"
            required
          />
        </div>
        <AppButton
          variant="secondary"
          type="submit"
          :loading="createInstallation.isPending.value"
        >
          Connect Bitbucket
        </AppButton>
      </div>
      <p v-if="bbError" class="mt-2 text-sm text-critical" role="alert">{{ bbError }}</p>
    </form>

    <div v-if="justCreated" class="secret-block">
      <template v-if="justCreated.webhook_secret">
        <p class="text-sm">
          Webhook secret — shown once. Paste it into the webhook's secret field.
        </p>
        <div class="mt-2 flex items-center gap-2">
          <code class="mono">{{ justCreated.webhook_secret }}</code>
          <CopyButton :text="justCreated.webhook_secret" label="Copy secret" />
        </div>
        <div class="mt-2 flex items-center gap-2">
          <code class="mono">{{ justCreated.webhook_url }}</code>
          <CopyButton :text="justCreated.webhook_url" label="Copy webhook URL" />
        </div>
      </template>
      <p v-else class="text-sm text-muted">
        The App's webhook is already configured — there is nothing to paste here.
      </p>
    </div>

    <div v-if="rotated" class="secret-block">
      <p class="text-sm">
        New webhook secret — shown once. Paste it into the webhook's secret field.
      </p>
      <div class="mt-2 flex items-center gap-2">
        <code class="mono">{{ rotated.secret }}</code>
        <CopyButton :text="rotated.secret" label="Copy secret" />
      </div>
    </div>

    <StateBlock
      :status="query.status.value"
      :error="query.error.value"
      :empty="rows.length === 0"
      empty-title="No code host connected yet"
      empty-detail="Connect GitHub, GitLab or Bitbucket above to start pulling pull requests."
    >
      <table class="w-full text-sm">
        <thead>
          <tr class="text-left text-muted">
            <th class="th">Provider</th>
            <th class="th">Name</th>
            <th class="th">Repositories</th>
            <th class="th">Last synced</th>
            <th class="th"></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in rows" :key="row.id" class="row">
            <td class="td">{{ PROVIDER_LABEL[row.provider] }}</td>
            <td class="td">
              {{ row.display_name || row.external_id }}
              <span v-if="row.last_error" class="text-critical"> · {{ row.last_error }}</span>
            </td>
            <td class="td">{{ row.repository_count }}</td>
            <td class="td text-faint">
              {{
                row.last_synced_at
                  ? formatTimestamp(row.last_synced_at)
                  : 'connected, never synced'
              }}
            </td>
            <td class="td">
              <div class="flex justify-end gap-2">
                <AppButton
                  v-if="row.provider !== 'github'"
                  variant="secondary"
                  size="sm"
                  :loading="rotateSecret.isPending.value"
                  @click="rotate(row)"
                >
                  Rotate secret
                </AppButton>
                <AppButton
                  variant="secondary"
                  size="sm"
                  :loading="deleteInstallation.isPending.value"
                  @click="removeRow(row)"
                >
                  {{ pendingRemoval === row.id ? 'Confirm remove?' : 'Remove' }}
                </AppButton>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </StateBlock>
  </div>
</template>

<style scoped>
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

.label {
  display: block;
  margin-bottom: 4px;
  font-size: var(--fs-sm);
  color: var(--ink-muted);
}

.field {
  height: 30px;
  padding: 0 8px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  font-size: var(--fs-sm);
}

.bitbucket-form {
  padding: 10px 12px;
  border-radius: var(--r-md);
  background: var(--surface-inset);
}

.secret-block {
  padding: 10px 12px;
  border-radius: var(--r-md);
  background: rgb(var(--warning-rgb) / 0.08);
  border: 1px solid rgb(var(--warning-rgb) / 0.32);
}

.mono {
  padding: 4px 8px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  font-family: var(--ff-mono);
  font-size: var(--fs-sm);
  overflow-x: auto;
  white-space: nowrap;
}
</style>
