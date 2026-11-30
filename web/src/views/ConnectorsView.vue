<script setup lang="ts">
/* Provider/connector settings.
 *
 * `backend/connectors/views.py` exposes the registry -- Mistral, DeepSeek, AWS
 * Bedrock, Google Vertex Agent Engine, Anthropic Claude Code usage -- as
 * GET/POST `settings/connectors`, `DELETE settings/connectors/{provider}` and
 * `POST connectors/{provider}/probe`. `AnthropicConnection` and
 * `LiteLLMConnection` are separate one-to-one models with their own paths and
 * are not part of this screen.
 *
 * The credential fields per provider are not returned by the backend -- there
 * is no `credential_fields` descriptor yet (see the plan's maintenance notes)
 * -- so this file keeps its own map, checked against each provider's
 * `from_config` by hand. A provider added to the registry appears in
 * `available` automatically; its form fields do not, until someone adds a row
 * here. */
import { computed, reactive, ref } from 'vue'

import { ApiError } from '@/api/client'
import {
  useConnectors,
  useCreateConnector,
  useDeleteConnector,
  useProbeConnector,
} from '@/api/queries'
import type { ConnectorProbeResponse } from '@/api/types'
import PageHeader from '@/components/shell/PageHeader.vue'
import AppButton from '@/components/ui/AppButton.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp } from '@/lib/format'
import { useTenant } from '@/lib/useTenant'

const { slug, name, session } = useTenant()
const query = useConnectors(slug)
const createConnector = useCreateConnector(slug)
const deleteConnector = useDeleteConnector(slug)
const probeConnector = useProbeConnector(slug)

const isAdmin = computed(() => session.role === 'owner' || session.role === 'admin')

const available = computed(() => query.data.value?.available ?? [])
const connections = computed(() => query.data.value?.connections ?? [])

const connectionFor = (provider: string) =>
  connections.value.find((connection) => connection.provider === provider)

// -- per-provider credential fields -------------------------------------------
//
// Confirmed against `backend/connectors/providers/*.py:from_config`. Vertex's
// non-secret field is `project_id`, not `project` -- worth calling out because
// it is easy to get wrong by analogy with the other providers' `project`-style
// names.

interface FieldSpec {
  group: 'creds' | 'config'
  name: string
  label: string
  secret?: boolean
}

const PROVIDER_FIELDS: Record<string, FieldSpec[]> = {
  mistral: [
    { group: 'creds', name: 'admin_key', label: 'Admin API key', secret: true },
    { group: 'config', name: 'workspace_id', label: 'Workspace ID (optional)' },
  ],
  deepseek: [{ group: 'creds', name: 'api_key', label: 'API key', secret: true }],
  aws_bedrock: [
    { group: 'creds', name: 'access_key_id', label: 'Access key ID' },
    { group: 'creds', name: 'secret_access_key', label: 'Secret access key', secret: true },
    { group: 'config', name: 'region', label: 'Region' },
  ],
  google_vertex_agent_engine: [
    { group: 'creds', name: 'service_account_json', label: 'Service account JSON', secret: true },
    { group: 'config', name: 'project_id', label: 'Project ID (optional)' },
    { group: 'config', name: 'location', label: 'Location (optional, default us-central1)' },
  ],
  // `AnthropicClaudeCodeProvider` has no `from_config` yet, so connecting this
  // one currently comes back as "cannot be connected through this endpoint
  // yet" -- the form is still shown, honestly, rather than hidden, because the
  // registry does not distinguish the two cases and hiding it would look like
  // an oversight rather than a known gap.
  anthropic_claude_code: [
    { group: 'creds', name: 'admin_key', label: 'Admin API key', secret: true },
  ],
}

// -- form state, one draft per provider ---------------------------------------

interface Draft {
  creds: Record<string, string>
  config: Record<string, string>
}

const drafts = reactive<Record<string, Draft>>({})

function draftFor(provider: string): Draft {
  return (drafts[provider] ??= { creds: {}, config: {} })
}

const probeResults = reactive<Record<string, ConnectorProbeResponse>>({})
const formErrors = reactive<Record<string, string>>({})
const pending = ref<string | null>(null)

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.body.detail ?? error.message
  return 'Something went wrong.'
}

function fieldsFor(provider: string): FieldSpec[] {
  return PROVIDER_FIELDS[provider] ?? []
}

function probeResultFor(provider: string): ConnectorProbeResponse | null {
  return probeResults[provider] ?? null
}

function payloadFor(provider: string) {
  const draft = draftFor(provider)
  return { provider, creds: draft.creds, config: draft.config }
}

function testConnection(provider: string) {
  delete formErrors[provider]
  pending.value = `probe:${provider}`
  probeConnector.mutate(payloadFor(provider), {
    onSuccess: (result) => {
      probeResults[provider] = result
    },
    onError: (error) => {
      formErrors[provider] = errorMessage(error)
    },
    onSettled: () => {
      pending.value = null
    },
  })
}

function connect(provider: string) {
  delete formErrors[provider]
  pending.value = `connect:${provider}`
  createConnector.mutate(payloadFor(provider), {
    onSuccess: () => {
      // Never echoed back, and the row switches to the connected view the
      // moment the list refetches -- nothing left to clear it for.
      delete drafts[provider]
      delete probeResults[provider]
    },
    onError: (error) => {
      formErrors[provider] = errorMessage(error)
    },
    onSettled: () => {
      pending.value = null
    },
  })
}

function remove(provider: string) {
  pending.value = `remove:${provider}`
  deleteConnector.mutate(provider, {
    onSettled: () => {
      pending.value = null
    },
  })
}
</script>

<template>
  <div>
    <PageHeader
      title="Connectors"
      :org="name"
      subtitle="Sync usage from providers that do not report through the agent, so the derived
        cost can be reconciled against what the vendor actually billed."
      :show-range="false"
    />

    <div class="flex flex-col gap-4 p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <template v-if="query.data.value">
          <AppPanel
            v-for="descriptor in available"
            :key="descriptor.key"
            :title="descriptor.display_name"
            :subtitle="descriptor.kind === 'managed_agent' ? 'Deployed agent' : 'Usage'"
          >
            <template v-if="connectionFor(descriptor.key)">
              <div class="flex items-center justify-between gap-4">
                <div class="text-sm">
                  <template v-if="connectionFor(descriptor.key)?.last_error">
                    <p class="text-critical">{{ connectionFor(descriptor.key)?.last_error }}</p>
                  </template>
                  <p v-else class="text-positive">Connected</p>
                  <p class="mt-1 text-muted">
                    Last synced
                    {{ formatTimestamp(connectionFor(descriptor.key)?.synced_at ?? null) }}
                  </p>
                </div>
                <AppButton
                  v-if="isAdmin"
                  variant="danger"
                  :loading="pending === `remove:${descriptor.key}`"
                  @click="remove(descriptor.key)"
                >
                  Remove
                </AppButton>
              </div>
            </template>

            <template v-else-if="isAdmin">
              <form class="flex flex-col gap-3" @submit.prevent="connect(descriptor.key)">
                <label v-for="field in fieldsFor(descriptor.key)" :key="field.name" class="block">
                  <span class="text-sm text-muted">{{ field.label }}</span>
                  <input
                    v-model="draftFor(descriptor.key)[field.group][field.name]"
                    class="field mono mt-1"
                    :type="field.secret ? 'password' : 'text'"
                    autocomplete="off"
                    spellcheck="false"
                  />
                </label>

                <p v-if="!fieldsFor(descriptor.key).length" class="text-sm text-muted">
                  No credential fields are known for this provider yet.
                </p>

                <p v-if="formErrors[descriptor.key]" class="text-sm text-critical" role="alert">
                  {{ formErrors[descriptor.key] }}
                </p>
                <p
                  v-else-if="probeResultFor(descriptor.key)"
                  class="text-sm"
                  :class="probeResultFor(descriptor.key)!.ok ? 'text-positive' : 'text-critical'"
                >
                  {{
                    probeResultFor(descriptor.key)!.hint ||
                    (probeResultFor(descriptor.key)!.ok
                      ? 'Credential accepted.'
                      : 'Credential rejected.')
                  }}
                </p>

                <div class="flex items-center gap-2">
                  <AppButton
                    type="button"
                    :loading="pending === `probe:${descriptor.key}`"
                    @click="testConnection(descriptor.key)"
                  >
                    Test
                  </AppButton>
                  <AppButton
                    type="submit"
                    variant="primary"
                    :loading="pending === `connect:${descriptor.key}`"
                  >
                    Connect
                  </AppButton>
                </div>
              </form>
            </template>

            <p v-else class="text-sm text-muted">Not connected.</p>
          </AppPanel>

          <p v-if="!available.length" class="py-10 text-center text-sm text-muted">
            No providers are registered.
          </p>
        </template>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.field {
  display: block;
  width: 100%;
  max-width: 28rem;
  padding: 7px 9px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-base);
}
.field:focus {
  outline: 2px solid rgb(var(--accent-rgb) / 0.45);
  outline-offset: -1px;
}
</style>
