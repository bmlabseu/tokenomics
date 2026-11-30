<script setup lang="ts">
/* The identity console: where a weak rung's proposal gets a human's decision.
 *
 * `backend/identity/views.py` is admin-gated end to end -- confirm, unlink,
 * and the verified-domains list that widens what the local-part rung may
 * infer. This screen is the only place any of that is reachable outside curl,
 * so the role gate here is cosmetic (a pasted link should degrade honestly);
 * the backend's `IsTenantAdmin` is the actual control.
 *
 * Confirming with no `user_id` accepts the ladder's own proposal; naming one
 * overrides it. Both go through the same mutation -- `identity.confirm` does
 * not care which door a link came through. A 409 means the account already
 * belongs to someone else's stronger claim (plan 010); the response only
 * carries the kept user's id, not their name or method, so the message here
 * is the honest version of what the backend actually said. */
import { computed, reactive, ref } from 'vue'

import { ApiError } from '@/api/client'
import {
  useAddDomain,
  useConfirmIdentity,
  useDomains,
  useRemoveDomain,
  useUnlinkAccount,
  useUnresolved,
} from '@/api/queries'
import type { ConfirmResponse, UnresolvedIdentity, VerifiedDomain } from '@/api/types'
import PageHeader from '@/components/shell/PageHeader.vue'
import AppButton from '@/components/ui/AppButton.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp } from '@/lib/format'
import { useTenant } from '@/lib/useTenant'

const { slug, name, session } = useTenant()

const isAdmin = computed(() => session.role === 'owner' || session.role === 'admin')

const unresolvedQuery = useUnresolved(slug)
const confirmIdentity = useConfirmIdentity(slug)
const unlinkAccount = useUnlinkAccount(slug)

const domainsQuery = useDomains(slug)
const addDomain = useAddDomain(slug)
const removeDomain = useRemoveDomain(slug)

const rows = computed(() => unresolvedQuery.data.value?.results ?? [])
const total = computed(() => unresolvedQuery.data.value?.total ?? 0)

/** Which action is in flight, so only its own row shows as saving. */
const pending = ref<string | null>(null)

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 409) {
      // `kept_user_id` is all the body carries -- the endpoint does not look
      // up a name or method for the link it is refusing to disturb.
      const keptId = error.body.kept_user_id
      return `Already linked to another person (id ${String(keptId ?? '?')}); unlink first.`
    }
    return error.body.detail ?? error.message
  }
  return 'Something went wrong.'
}

// -- the unresolved queue -----------------------------------------------------

const expandedEvidence = reactive<Record<number, boolean>>({})
function toggleEvidence(accountId: number) {
  expandedEvidence[accountId] = !expandedEvidence[accountId]
}

const chooseDraft = reactive<Record<number, string>>({})
const rowError = reactive<Record<number, string>>({})
/** The result of a confirm that just happened, kept until the queue refetches
 *  and the row leaves it -- long enough to offer an immediate undo. */
const justLinked = reactive<Record<number, ConfirmResponse>>({})

function confirmProposal(row: UnresolvedIdentity) {
  delete rowError[row.account_id]
  pending.value = `confirm:${row.account_id}`
  confirmIdentity.mutate(
    { accountId: row.account_id },
    {
      onSuccess: (result) => {
        justLinked[row.account_id] = result
      },
      onError: (error) => {
        rowError[row.account_id] = errorMessage(error)
      },
      onSettled: () => {
        pending.value = null
      },
    },
  )
}

function confirmChosen(row: UnresolvedIdentity) {
  const raw = (chooseDraft[row.account_id] ?? '').trim()
  const userId = Number(raw)
  if (!raw || !Number.isInteger(userId)) {
    rowError[row.account_id] = 'Enter a numeric person id.'
    return
  }
  delete rowError[row.account_id]
  pending.value = `choose:${row.account_id}`
  confirmIdentity.mutate(
    { accountId: row.account_id, userId },
    {
      onSuccess: (result) => {
        justLinked[row.account_id] = result
        delete chooseDraft[row.account_id]
      },
      onError: (error) => {
        rowError[row.account_id] = errorMessage(error)
      },
      onSettled: () => {
        pending.value = null
      },
    },
  )
}

function undoLink(accountId: number) {
  pending.value = `unlink:${accountId}`
  unlinkAccount.mutate(accountId, {
    onSuccess: () => {
      delete justLinked[accountId]
    },
    onSettled: () => {
      pending.value = null
    },
  })
}

// -- verified domains ----------------------------------------------------------

const domains = computed(() => domainsQuery.data.value?.results ?? [])
const domainDraft = ref('')
const domainError = ref('')

function submitDomain() {
  const value = domainDraft.value.trim()
  if (!value) return
  domainError.value = ''
  pending.value = 'add-domain'
  addDomain.mutate(value, {
    onSuccess: () => {
      domainDraft.value = ''
    },
    onError: (error) => {
      domainError.value = errorMessage(error)
    },
    onSettled: () => {
      pending.value = null
    },
  })
}

function removeDomainRow(domain: VerifiedDomain) {
  pending.value = `remove-domain:${domain.id}`
  removeDomain.mutate(domain.id, {
    onSettled: () => {
      pending.value = null
    },
  })
}
</script>

<template>
  <div>
    <PageHeader
      title="Identity"
      :org="name"
      subtitle="The queue the resolution ladder could not place, and the domains its weakest rung may infer from."
      :show-range="false"
    />

    <div v-if="!isAdmin" class="p-6">
      <AppPanel>
        <StateBlock status="success" empty empty-title="Admins only">
          <template #empty-actions>
            <p class="text-sm text-muted">
              Confirming an identity or widening a verified domain is an administrative action.
              Ask an owner or admin of this organisation for access.
            </p>
          </template>
        </StateBlock>
      </AppPanel>
    </div>

    <div v-else class="flex flex-col gap-4 p-6">
      <AppPanel title="Unresolved accounts" flush>
        <template #actions>
          <p class="text-sm text-muted">Showing {{ rows.length }} of {{ total }}</p>
        </template>

        <StateBlock
          :status="unresolvedQuery.status.value"
          :error="unresolvedQuery.error.value"
          :empty="rows.length === 0"
          empty-title="Nothing unresolved"
          empty-detail="Every account the ladder has seen so far landed on a person."
        >
          <table class="w-full text-sm">
            <thead>
              <tr>
                <th class="th text-left">Account</th>
                <th class="th text-left">Source</th>
                <th class="th text-left">First seen</th>
                <th class="th text-left">Last seen</th>
                <th class="th text-right">Attempts</th>
                <th class="th text-left">Proposal</th>
                <th class="th text-left">Actions</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="row in rows" :key="row.account_id">
                <tr class="row">
                  <td class="td">
                    <p class="text-strong">{{ row.kind }}: {{ row.value }}</p>
                    <p v-if="row.full_name" class="text-muted">{{ row.full_name }}</p>
                    <button
                      type="button"
                      class="evidence-toggle"
                      @click="toggleEvidence(row.account_id)"
                    >
                      {{ expandedEvidence[row.account_id] ? 'Hide evidence' : 'Show evidence' }}
                    </button>
                  </td>
                  <td class="td text-muted">{{ row.source }}</td>
                  <td class="td text-muted">{{ formatTimestamp(row.first_seen_at) }}</td>
                  <td class="td text-muted">{{ formatTimestamp(row.last_seen_at) }}</td>
                  <td class="td num">{{ row.attempts }}</td>
                  <td class="td">
                    <template v-if="row.proposal">
                      <p class="text-strong">{{ row.proposal.user.name }}</p>
                      <p class="text-muted">{{ row.proposal.user.primary_email }}</p>
                      <!-- Unrounded, on purpose: an admin trusting a guess needs the
                           number the ladder actually held, not a word chosen for it. -->
                      <p class="text-faint">
                        {{ row.proposal.method }} · confidence {{ row.proposal.confidence }}
                      </p>
                    </template>
                    <p v-else class="text-muted">No proposal</p>
                  </td>
                  <td class="td">
                    <template v-if="justLinked[row.account_id]">
                      <p class="text-positive">
                        Linked to {{ justLinked[row.account_id]!.user.name }}
                      </p>
                      <AppButton
                        variant="danger"
                        :loading="pending === `unlink:${row.account_id}`"
                        @click="undoLink(row.account_id)"
                      >
                        Unlink
                      </AppButton>
                    </template>
                    <template v-else>
                      <div class="flex flex-col gap-2">
                        <AppButton
                          v-if="row.proposal"
                          variant="primary"
                          :loading="pending === `confirm:${row.account_id}`"
                          @click="confirmProposal(row)"
                        >
                          Confirm proposal
                        </AppButton>
                        <div class="flex items-center gap-1">
                          <input
                            v-model="chooseDraft[row.account_id]"
                            type="number"
                            placeholder="Person id"
                            class="choose-field"
                          />
                          <AppButton
                            :loading="pending === `choose:${row.account_id}`"
                            @click="confirmChosen(row)"
                          >
                            Choose person…
                          </AppButton>
                        </div>
                        <p
                          v-if="rowError[row.account_id]"
                          class="text-sm text-critical"
                          role="alert"
                        >
                          {{ rowError[row.account_id] }}
                        </p>
                      </div>
                    </template>
                  </td>
                </tr>
                <tr v-if="expandedEvidence[row.account_id]" class="row">
                  <td class="td" colspan="7">
                    <pre class="evidence">{{ JSON.stringify(row.evidence, null, 2) }}</pre>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </StateBlock>
      </AppPanel>

      <AppPanel
        title="Verified domains"
        subtitle="Widens what the local-part rung may infer. Adding a domain does not verify it -- verification is a separate, deliberate step."
      >
        <StateBlock
          :status="domainsQuery.status.value"
          :error="domainsQuery.error.value"
          :empty="domains.length === 0"
          empty-title="No verified domains"
          empty-detail="The local-part rung has nothing to reason about yet."
        >
          <ul class="flex flex-col gap-2">
            <li v-for="domain in domains" :key="domain.id" class="domain-row">
              <span class="text-strong">{{ domain.domain }}</span>
              <span :class="domain.is_verified ? 'text-positive' : 'text-muted'">
                {{ domain.is_verified ? 'Verified' : 'Not verified yet' }}
              </span>
              <AppButton
                variant="danger"
                :loading="pending === `remove-domain:${domain.id}`"
                @click="removeDomainRow(domain)"
              >
                Remove
              </AppButton>
            </li>
          </ul>
        </StateBlock>

        <form class="mt-4 flex items-center gap-2" @submit.prevent="submitDomain">
          <input
            v-model="domainDraft"
            type="text"
            placeholder="example.com"
            class="choose-field domain-input"
          />
          <AppButton type="submit" variant="primary" :loading="pending === 'add-domain'">
            Add domain
          </AppButton>
        </form>
        <p v-if="domainError" class="mt-2 text-sm text-critical" role="alert">
          {{ domainError }}
        </p>
      </AppPanel>
    </div>
  </div>
</template>

<style scoped>
.th {
  padding: 10px 16px;
  font-weight: 500;
  color: rgb(var(--ink-muted-rgb));
  border-bottom: 1px solid rgb(var(--line-rgb));
  white-space: nowrap;
}
.td {
  padding: 9px 16px;
  border-bottom: 1px solid rgb(var(--line-rgb));
  vertical-align: top;
}
.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.row:hover {
  background: rgb(var(--surface-raised-rgb));
}

.evidence-toggle {
  margin-top: 4px;
  color: var(--accent-quiet);
  font-size: var(--fs-sm);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.evidence {
  max-width: 100%;
  padding: 10px;
  overflow-x: auto;
  border-radius: var(--r-sm);
  background: rgb(var(--surface-inset-rgb) / 0.7);
  font-size: var(--fs-sm);
  white-space: pre-wrap;
  word-break: break-word;
}

.choose-field {
  width: 8rem;
  padding: 6px 8px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-base);
}

.domain-input {
  width: 16rem;
}

.domain-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.55);
}
.domain-row:last-child {
  border-bottom: none;
}
</style>
