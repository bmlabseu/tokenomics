<script setup lang="ts">
/* Agent setup, rendered entirely from the descriptors the backend returns.
 *
 * There is no CLI name in this file, and there must not be: `GET
 * onboarding/setup` returns one declarative descriptor per agent, and adding a
 * CLI is a module in `backend/onboarding/agents/`, never a change here.
 * Unsupported agents get a tab too -- a missing tab reads as "we forgot", which
 * is a worse claim than "not yet, and here is why". */
import { TabsContent, TabsList, TabsRoot, TabsTrigger } from 'reka-ui'
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'

import { useInstallations, useRotateKey, useSetup, useVerify } from '@/api/queries'
import type { AgentDescriptor, Snippet } from '@/api/types'
import SnippetBlock from '@/components/onboarding/SnippetBlock.vue'
import VerifyPanel from '@/components/onboarding/VerifyPanel.vue'
import PageHeader from '@/components/shell/PageHeader.vue'
import AppButton from '@/components/ui/AppButton.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import CopyButton from '@/components/ui/CopyButton.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { useTenant } from '@/lib/useTenant'
import { useQueryParam } from '@/lib/urlState'

const router = useRouter()
const { slug, name, session } = useTenant()
const setup = useSetup(slug)
const rotate = useRotateKey(slug)

// The installations endpoint is IsTenantAdmin-gated (a credential is a write
// to a secret store), so this mirrors that gate rather than firing a request
// a plain member's role will never let through -- the same reasoning
// `SettingsView`'s `isAdminOrOwner` gate gives for the audit panel.
const isAdminOrOwner = computed(() => session.role === 'owner' || session.role === 'admin')

// Cost has to be placed on a pull request, and nothing creates one without a
// connected code host -- see docs/repository-scope.md's "connecting a VCS app
// is all it takes". A row here either way, so an org that has already
// connected sees confirmation rather than a prompt that never goes away.
const installations = useInstallations(computed(() => (isAdminOrOwner.value ? slug.value : '')))
const repositoryCount = computed(() =>
  (installations.data.value?.installations ?? []).reduce(
    (total, row) => total + row.repository_count,
    0,
  ),
)

// The selected agent is in the URL: "here is how to set up X" is a link people
// send each other, and it has to land on X.
const agentKey = useQueryParam('agent', '')
const agents = computed(() => setup.data.value?.agents ?? [])
const selected = computed({
  get: () => agentKey.value || agents.value[0]?.key || '',
  set: (value: string) => {
    agentKey.value = value
  },
})

const polling = ref(false)
const verify = useVerify(slug, polling)

function snippetFor(agent: AgentDescriptor, id: string): Snippet | undefined {
  return agent.snippets.find((snippet) => snippet.id === id)
}
</script>

<template>
  <div>
    <PageHeader
      title="Agent setup"
      :org="name"
      subtitle="Point an agent at this endpoint and it starts reporting. Nothing here collects prompt or code content."
      :show-range="false"
    />

    <div class="p-6">
      <StateBlock :status="setup.status.value" :error="setup.error.value">
        <div v-if="setup.data.value" class="flex flex-col gap-5">
          <!-- Cost lands nowhere without a connected code host -- see
               docs/repository-scope.md: "connecting a VCS app is all it takes". -->
          <AppPanel v-if="isAdminOrOwner" title="Connect your code host">
            <p v-if="repositoryCount > 0" class="text-sm text-strong">
              {{ repositoryCount }} {{ repositoryCount === 1 ? 'repository' : 'repositories' }}
              connected.
            </p>
            <p v-else class="text-sm text-muted">
              Pull requests only reach Tokenomics once a code host is connected. Nothing here
              collects prompt or code content — only the repository, branch and pull-request
              metadata a webhook already carries.
            </p>
            <template #actions>
              <AppButton @click="router.push({ name: 'settings', query: { org: slug } })">
                {{ repositoryCount > 0 ? 'Manage in Settings' : 'Connect a code host' }}
              </AppButton>
            </template>
          </AppPanel>

          <!-- Endpoint and key: the two values every descriptor substitutes. -->
          <AppPanel title="Your endpoint and ingest key">
            <dl class="grid gap-3 sm:grid-cols-2">
              <div>
                <dt class="text-sm text-muted">OTLP endpoint</dt>
                <dd class="mt-1 flex items-center gap-2">
                  <code class="value">{{ setup.data.value.endpoint }}</code>
                  <CopyButton :text="setup.data.value.endpoint" label="Copy endpoint" />
                </dd>
              </div>
              <div>
                <dt class="text-sm text-muted">
                  Ingest key
                  <span class="text-faint">· {{ setup.data.value.ingest_key.label }}</span>
                </dt>
                <dd class="mt-1 flex items-center gap-2">
                  <code class="value">{{ setup.data.value.ingest_key.value }}</code>
                  <CopyButton
                    v-if="setup.data.value.ingest_key.available"
                    :text="setup.data.value.ingest_key.value"
                    label="Copy key"
                  />
                </dd>
              </div>
            </dl>

            <p class="mt-3 text-sm text-muted">
              Tenant identity comes from this key, never from anything the agent claims about
              itself.
              <template v-if="!setup.data.value.ingest_key.available">
                Keys are shown once. Generate a new one if you no longer have it — that revokes
                the current key.
              </template>
            </p>

            <template #actions>
              <AppButton :loading="rotate.isPending.value" @click="rotate.mutate()">
                {{ setup.data.value.ingest_key.available ? 'Rotate key' : 'Generate key' }}
              </AppButton>
            </template>
          </AppPanel>

          <p v-if="rotate.isSuccess.value" class="rotate-note">
            A new key is in use, shown above until you leave this page. Any machine still holding
            the previous one has stopped reporting — update it with the snippets below.
          </p>

          <!-- One tab per descriptor, in the order the backend returned them. -->
          <TabsRoot v-model="selected" class="tabs">
            <TabsList class="tab-list" aria-label="Coding agents">
              <TabsTrigger
                v-for="agent in agents"
                :key="agent.key"
                :value="agent.key"
                class="tab"
              >
                {{ agent.label }}
                <span v-if="!agent.supported" class="pill">not yet</span>
              </TabsTrigger>
            </TabsList>

            <TabsContent
              v-for="agent in agents"
              :key="agent.key"
              :value="agent.key"
              class="pt-5 focus:outline-none"
            >
              <!-- Supported: install, steps, snippets, then verification. -->
              <div v-if="agent.supported" class="flex flex-col gap-5">
                <AppPanel v-if="agent.install.label || agent.install.command" title="Install">
                  <p v-if="agent.install.label" class="text-sm text-muted">
                    {{ agent.install.label }}
                  </p>
                  <div v-if="agent.install.command" class="mt-2 flex items-center gap-2">
                    <code class="value flex-1">{{ agent.install.command }}</code>
                    <CopyButton :text="agent.install.command" />
                  </div>
                  <a
                    v-if="agent.install.docs_url"
                    :href="agent.install.docs_url"
                    class="mt-2 inline-block text-sm link"
                    rel="noreferrer noopener"
                    target="_blank"
                  >
                    Vendor documentation
                  </a>
                </AppPanel>

                <ol v-if="agent.steps.length" class="flex flex-col gap-4">
                  <li v-for="(step, index) in agent.steps" :key="step.id" class="step">
                    <span class="step-num num">{{ index + 1 }}</span>
                    <div class="min-w-0 flex-1">
                      <h3 class="text-md">{{ step.title }}</h3>
                      <p v-if="step.detail" class="mt-1 max-w-3xl text-sm text-muted">
                        {{ step.detail }}
                      </p>
                      <SnippetBlock
                        v-if="step.snippet_id && snippetFor(agent, step.snippet_id)"
                        class="mt-3"
                        :snippet="snippetFor(agent, step.snippet_id)!"
                      />
                    </div>
                  </li>
                </ol>

                <!-- Snippets no step claimed, so nothing the backend sent is dropped. -->
                <AppPanel
                  v-if="
                    agent.snippets.filter(
                      (snippet) => !agent.steps.some((step) => step.snippet_id === snippet.id),
                    ).length
                  "
                  title="Other formats"
                >
                  <div class="flex flex-col gap-3">
                    <SnippetBlock
                      v-for="snippet in agent.snippets.filter(
                        (candidate) =>
                          !agent.steps.some((step) => step.snippet_id === candidate.id),
                      )"
                      :key="snippet.id"
                      :snippet="snippet"
                    />
                  </div>
                </AppPanel>

                <AppPanel v-if="agent.notes.length" title="Good to know">
                  <ul class="notes">
                    <li v-for="(note, index) in agent.notes" :key="index">{{ note }}</li>
                  </ul>
                </AppPanel>

                <AppPanel title="Verify">
                  <div v-if="agent.verify.command" class="mb-4 flex items-center gap-2">
                    <code class="value flex-1">{{ agent.verify.command }}</code>
                    <CopyButton :text="agent.verify.command" />
                  </div>
                  <VerifyPanel
                    :data="verify.data.value"
                    :polling="polling"
                    :fetching="verify.isFetching.value"
                    @start="polling = true"
                    @recheck="verify.refetch()"
                  />
                </AppPanel>
              </div>

              <!-- Unsupported: the reason, honestly, and what we can do instead. -->
              <div v-else class="flex flex-col gap-5">
                <AppPanel title="No local setup for this agent yet">
                  <p class="max-w-3xl text-sm">{{ agent.reason }}</p>
                  <ul v-if="agent.notes.length" class="notes mt-4">
                    <li v-for="(note, index) in agent.notes" :key="index">{{ note }}</li>
                  </ul>
                </AppPanel>

                <AppPanel v-if="agent.alternative" :title="agent.alternative.label">
                  <p class="max-w-3xl text-sm text-muted">{{ agent.alternative.detail }}</p>
                  <a
                    v-if="agent.alternative.docs_url"
                    :href="agent.alternative.docs_url"
                    class="mt-2 inline-block text-sm link"
                    rel="noreferrer noopener"
                    target="_blank"
                  >
                    How this works
                  </a>
                </AppPanel>
              </div>
            </TabsContent>
          </TabsRoot>
        </div>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.value {
  display: block;
  padding: 5px 8px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink-strong);
  font-family: var(--ff-mono);
  font-size: var(--fs-sm);
  overflow-x: auto;
  white-space: nowrap;
}

/* Chips that wrap as whole items: fifteen agents never fit one underlined
 * row, and squeezing them broke every name across two lines. */
.tab-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 12px;
  border-radius: var(--r-md);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink-muted);
  font-size: var(--fs-base);
  white-space: nowrap;
  transition:
    background-color 120ms,
    color 120ms,
    box-shadow 120ms;
}
.tab:hover {
  color: var(--ink-strong);
  box-shadow: inset 0 0 0 1px var(--line-strong);
}
.tab[data-state='active'] {
  background: rgb(var(--accent-rgb) / 0.14);
  box-shadow: inset 0 0 0 1px rgb(var(--accent-rgb) / 0.55);
  color: var(--ink-strong);
  font-weight: 500;
}

.pill {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink-faint);
  font-size: var(--fs-xs);
  font-weight: 400;
  white-space: nowrap;
}

.step {
  display: flex;
  gap: 12px;
}

.step-num {
  flex: none;
  width: 22px;
  height: 22px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  text-align: center;
}

.notes {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-left: 16px;
  list-style: disc;
  color: var(--ink-muted);
  font-size: var(--fs-sm);
}

.rotate-note {
  padding: 9px 12px;
  border-radius: var(--r-md);
  background: rgb(var(--warning-rgb) / 0.08);
  border: 1px solid rgb(var(--warning-rgb) / 0.32);
  font-size: var(--fs-sm);
}

.link {
  color: var(--accent-quiet);
  text-decoration: underline;
  text-underline-offset: 2px;
}
</style>
