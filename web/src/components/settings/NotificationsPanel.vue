<script setup lang="ts">
/* Weekly digest targets, budget rules and the delivery log.
 *
 * Self-contained, like AuditLog and InstallationsPanel: it runs its own
 * queries so SettingsView just drops it into a panel. */
import { computed, ref } from 'vue'

import { ApiError } from '@/api/client'
import {
  useBudgetRules,
  useCreateBudgetRule,
  useCreateNotificationTarget,
  useDeleteBudgetRule,
  useDeleteNotificationTarget,
  useNotificationLog,
  useNotificationTargets,
  useTestBudgetRule,
  useUpdateBudgetRule,
} from '@/api/queries'
import type {
  BudgetRule,
  BudgetScopeKind,
  BudgetWindow,
  NotificationTargetKind,
} from '@/api/types'
import AppButton from '@/components/ui/AppButton.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp, formatUsd, micros } from '@/lib/format'

const props = defineProps<{ slug: string }>()
const slug = computed(() => props.slug)

// -- targets ------------------------------------------------------------------

const targetsQuery = useNotificationTargets(slug)
const createTarget = useCreateNotificationTarget(slug)
const deleteTarget = useDeleteNotificationTarget(slug)
const targets = computed(() => targetsQuery.data.value?.targets ?? [])

const newKind = ref<NotificationTargetKind>('email')
const newAddress = ref('')
const newSecret = ref('')
const targetError = ref('')

function addTarget() {
  targetError.value = ''
  createTarget.mutate(
    {
      kind: newKind.value,
      address: newAddress.value.trim(),
      secret: newKind.value === 'webhook' ? newSecret.value.trim() || undefined : undefined,
    },
    {
      onSuccess: () => {
        newAddress.value = ''
        newSecret.value = ''
      },
      onError: (error) => {
        targetError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not create the target.')
            : 'Could not create the target.'
      },
    },
  )
}

// -- budget rules ---------------------------------------------------------------

const budgetsQuery = useBudgetRules(slug)
const createRule = useCreateBudgetRule(slug)
const updateRule = useUpdateBudgetRule(slug)
const deleteRule = useDeleteBudgetRule(slug)
const testRule = useTestBudgetRule(slug)
const rules = computed(() => budgetsQuery.data.value?.rules ?? [])

const ruleScopeKind = ref<BudgetScopeKind>('org')
const ruleScopeKey = ref('')
const ruleWindow = ref<BudgetWindow>('month')
const ruleThreshold = ref('')
const ruleTarget = ref<number | null>(null)
const ruleError = ref('')

function addRule() {
  ruleError.value = ''
  if (!ruleTarget.value) {
    ruleError.value = 'Choose a notification target first.'
    return
  }
  const dollars = Number(ruleThreshold.value)
  if (!Number.isFinite(dollars) || dollars <= 0) {
    ruleError.value = 'Threshold must be a positive amount.'
    return
  }
  createRule.mutate(
    {
      scope_kind: ruleScopeKind.value,
      scope_key: ruleScopeKind.value === 'org' ? '' : ruleScopeKey.value.trim(),
      window: ruleWindow.value,
      threshold_usd_micros: micros(dollars * 1_000_000),
      target: ruleTarget.value,
      enabled: true,
    },
    {
      onSuccess: () => {
        ruleScopeKey.value = ''
        ruleThreshold.value = ''
      },
      onError: (error) => {
        ruleError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not create the rule.')
            : 'Could not create the rule.'
      },
    },
  )
}

function toggleRule(rule: BudgetRule) {
  updateRule.mutate({ id: rule.id, enabled: !rule.enabled })
}

const testResult = ref<{ id: number; success: boolean; error: string } | null>(null)

function sendTest(rule: BudgetRule) {
  testRule.mutate(rule.id, {
    onSuccess: (data) => {
      testResult.value = { id: rule.id, success: data.success, error: data.error }
    },
  })
}

// -- delivery log ---------------------------------------------------------------

const before = ref<number | null>(null)
const logQuery = useNotificationLog(slug, before)
const logRows = computed(() => logQuery.data.value?.events ?? [])
</script>

<template>
  <div class="flex flex-col gap-8">
    <section>
      <h3 class="section-title">Notification targets</h3>
      <p class="text-sm text-muted">
        Where the weekly digest and budget alerts get delivered: an email address, a signed
        webhook, or a Slack incoming webhook.
      </p>

      <form class="mt-3 flex flex-wrap items-end gap-3" @submit.prevent="addTarget">
        <div>
          <label class="label" for="target-kind">Kind</label>
          <select id="target-kind" v-model="newKind" class="field">
            <option value="email">Email</option>
            <option value="webhook">Webhook</option>
            <option value="slack">Slack</option>
          </select>
        </div>
        <div>
          <label class="label" for="target-address">
            {{ newKind === 'email' ? 'Email address' : 'URL' }}
          </label>
          <input id="target-address" v-model="newAddress" type="text" class="field" required />
        </div>
        <div v-if="newKind === 'webhook'">
          <label class="label" for="target-secret">Signing secret (optional)</label>
          <input id="target-secret" v-model="newSecret" type="password" class="field" />
        </div>
        <AppButton type="submit" :loading="createTarget.isPending.value">Add target</AppButton>
      </form>
      <p v-if="targetError" class="mt-2 text-sm text-critical" role="alert">{{ targetError }}</p>

      <div class="mt-3">
        <StateBlock
          :status="targetsQuery.status.value"
          :error="targetsQuery.error.value"
          :empty="targets.length === 0"
          empty-title="No notification targets yet"
          empty-detail="Add one above to enable the weekly digest or a budget alert."
        >
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-muted">
                <th class="th">Kind</th>
                <th class="th">Address</th>
                <th class="th">Added</th>
                <th class="th"></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="target in targets" :key="target.id" class="row">
                <td class="td">{{ target.kind }}</td>
                <td class="td mono">{{ target.address }}</td>
                <td class="td text-faint">{{ formatTimestamp(target.created_at) }}</td>
                <td class="td">
                  <AppButton
                    variant="secondary"
                    size="sm"
                    :loading="deleteTarget.isPending.value"
                    @click="deleteTarget.mutate(target.id)"
                  >
                    Remove
                  </AppButton>
                </td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </div>
    </section>

    <section>
      <h3 class="section-title">Budget alerts</h3>
      <p class="text-sm text-muted">
        Alert a target once per window when a scope's spend crosses a threshold.
      </p>

      <form class="mt-3 flex flex-wrap items-end gap-3" @submit.prevent="addRule">
        <div>
          <label class="label" for="rule-scope">Scope</label>
          <select id="rule-scope" v-model="ruleScopeKind" class="field">
            <option value="org">Whole organisation</option>
            <option value="team">Team</option>
            <option value="repo">Repository</option>
            <option value="developer">Developer</option>
          </select>
        </div>
        <div v-if="ruleScopeKind !== 'org'">
          <label class="label" for="rule-scope-key">
            {{
              ruleScopeKind === 'team'
                ? 'Team id'
                : ruleScopeKind === 'repo'
                  ? 'Repo key'
                  : 'Developer id'
            }}
          </label>
          <input id="rule-scope-key" v-model="ruleScopeKey" type="text" class="field" required />
        </div>
        <div>
          <label class="label" for="rule-window">Window</label>
          <select id="rule-window" v-model="ruleWindow" class="field">
            <option value="day">Day</option>
            <option value="week">Week</option>
            <option value="month">Month</option>
          </select>
        </div>
        <div>
          <label class="label" for="rule-threshold">Threshold (USD)</label>
          <input
            id="rule-threshold"
            v-model="ruleThreshold"
            type="number"
            min="0"
            step="0.01"
            class="field"
            required
          />
        </div>
        <div>
          <label class="label" for="rule-target">Target</label>
          <select id="rule-target" v-model.number="ruleTarget" class="field" required>
            <option :value="null" disabled>Choose one</option>
            <option v-for="target in targets" :key="target.id" :value="target.id">
              {{ target.kind }}: {{ target.address }}
            </option>
          </select>
        </div>
        <AppButton type="submit" :loading="createRule.isPending.value">Add rule</AppButton>
      </form>
      <p v-if="ruleError" class="mt-2 text-sm text-critical" role="alert">{{ ruleError }}</p>

      <div class="mt-3">
        <StateBlock
          :status="budgetsQuery.status.value"
          :error="budgetsQuery.error.value"
          :empty="rules.length === 0"
          empty-title="No budget rules yet"
          empty-detail="Add one above once you have a notification target."
        >
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-muted">
                <th class="th">Scope</th>
                <th class="th">Window</th>
                <th class="th">Threshold</th>
                <th class="th">Last fired</th>
                <th class="th">Enabled</th>
                <th class="th"></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="rule in rules" :key="rule.id" class="row">
                <td class="td">
                  {{ rule.scope_kind }}{{ rule.scope_key ? `: ${rule.scope_key}` : '' }}
                </td>
                <td class="td">{{ rule.window }}</td>
                <td class="td">{{ formatUsd(micros(rule.threshold_usd_micros)) }}</td>
                <td class="td text-faint">
                  {{ rule.last_fired_at ? formatTimestamp(rule.last_fired_at) : 'never' }}
                </td>
                <td class="td">
                  <button type="button" class="cloud-button" @click="toggleRule(rule)">
                    {{ rule.enabled ? 'on' : 'off' }}
                  </button>
                </td>
                <td class="td">
                  <div class="flex justify-end gap-2">
                    <AppButton
                      variant="secondary"
                      size="sm"
                      :loading="testRule.isPending.value"
                      @click="sendTest(rule)"
                    >
                      Test
                    </AppButton>
                    <AppButton
                      variant="secondary"
                      size="sm"
                      :loading="deleteRule.isPending.value"
                      @click="deleteRule.mutate(rule.id)"
                    >
                      Remove
                    </AppButton>
                  </div>
                  <p
                    v-if="testResult && testResult.id === rule.id"
                    class="mt-1 text-xs"
                    :class="testResult.success ? 'text-muted' : 'text-critical'"
                  >
                    {{ testResult.success ? 'Test sent.' : `Failed: ${testResult.error}` }}
                  </p>
                </td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </div>
    </section>

    <section>
      <h3 class="section-title">Delivery log</h3>
      <StateBlock
        :status="logQuery.status.value"
        :error="logQuery.error.value"
        :empty="logRows.length === 0"
        empty-title="Nothing has been sent yet"
      >
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-muted">
              <th class="th">When</th>
              <th class="th">Kind</th>
              <th class="th">Target</th>
              <th class="th">Outcome</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in logRows" :key="row.id" class="row">
              <td class="td text-faint">{{ formatTimestamp(row.sent_at) }}</td>
              <td class="td">{{ row.kind }}</td>
              <td class="td mono">{{ row.target_label }}</td>
              <td class="td" :class="row.success ? '' : 'text-critical'">
                {{ row.success ? 'sent' : `failed: ${row.error}` }}
              </td>
            </tr>
          </tbody>
        </table>
        <div v-if="logQuery.data.value?.next_before" class="mt-3 flex justify-center">
          <button
            type="button"
            class="load-older"
            @click="before = logQuery.data.value!.next_before"
          >
            Load older
          </button>
        </div>
      </StateBlock>
    </section>
  </div>
</template>

<style scoped>
.section-title {
  font-size: var(--fs-md);
  font-weight: 600;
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

.cloud-button {
  padding: 4px 10px;
  border-radius: var(--r-xs);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink-muted);
  font-size: var(--fs-sm);
}

.load-older {
  padding: 6px 14px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
}
.load-older:hover {
  background: var(--surface);
}
</style>
