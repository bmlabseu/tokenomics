<script setup lang="ts">
/* The organisation's data policy, and the repository filter in particular.
 *
 * Readable by any member on purpose: someone whose own numbers are suppressed
 * deserves to see the rule that suppressed them without asking an admin. What
 * they may *change* is a different question, and this screen mirrors the
 * answer `CanChangePolicy` gives rather than inventing a second one.
 *
 * The mirror is a rendering hint, never a control. Every switch here is
 * checked again server-side, and a stale page that offers a control it should
 * not gets a 403 rather than a quiet success. */
import { computed, reactive, ref, watch } from 'vue'

import { ApiError } from '@/api/client'
import {
  useApiKeys,
  useAttributionRules,
  useClosePeriod,
  useCreateApiKey,
  useDataPolicy,
  useInvitations,
  useInviteMember,
  useMembers,
  usePeriods,
  useReconciliation,
  useRemoveMember,
  useRevokeApiKey,
  useRevokeInvitation,
  useTeamOptions,
  useUpdateDataPolicy,
  useUpdateMember,
} from '@/api/queries'
import type {
  CloseCheck,
  DataPolicyPatch,
  Member,
  Role as MemberRole,
  VcsProvider,
} from '@/api/types'
import AuditLog from '@/components/AuditLog.vue'
import FeatureGate from '@/components/FeatureGate.vue'
import BillingPanel from '@/components/settings/BillingPanel.vue'
import InstallationsPanel from '@/components/settings/InstallationsPanel.vue'
import NotificationsPanel from '@/components/settings/NotificationsPanel.vue'
import SecurityPanel from '@/components/settings/SecurityPanel.vue'
import VendorPlansPanel from '@/components/settings/VendorPlansPanel.vue'
import PageHeader from '@/components/shell/PageHeader.vue'
import MetricValue from '@/components/trust/MetricValue.vue'
import AppButton from '@/components/ui/AppButton.vue'
import AppPanel from '@/components/ui/AppPanel.vue'
import CopyButton from '@/components/ui/CopyButton.vue'
import PolicySwitch from '@/components/ui/PolicySwitch.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatUsd, micros } from '@/lib/format'
import { canSetRole, canTouchMember } from '@/lib/memberPermissions'
import { OWNER_ONLY, repoScopeLock } from '@/lib/policyPermissions'
import { useDateRange, useQueryParam } from '@/lib/urlState'
import { useTenant } from '@/lib/useTenant'

const PROVIDER_NAME: Record<VcsProvider, string> = {
  github: 'GitHub',
  gitlab: 'GitLab',
  bitbucket: 'Bitbucket',
}

/** The GitHub/GitLab install callback redirects here with `?connected=`.
 * Read once into a plain ref and stripped from the URL -- see
 * `useQueryParam` -- so refreshing the settings page does not keep
 * re-showing a banner for a connection that already happened. Read before
 * clearing: a computed derived from the query param would go blank the
 * instant the param is cleared, and the banner would never actually render. */
const connectedParam = useQueryParam('connected', '')
const connectedProvider = connectedParam.value as VcsProvider | ''
const connectedBanner = ref(connectedProvider ? PROVIDER_NAME[connectedProvider] : '')
if (connectedParam.value) connectedParam.value = ''

const { slug, name, session } = useTenant()
const query = useDataPolicy(slug)
const update = useUpdateDataPolicy(slug)

// Reconciliation is window-scoped even though the rest of this screen is not;
// the date range is not rendered here, so it uses the URL default window only.
const { start, end } = useDateRange()
const reconciliation = useReconciliation({ slug, start, end })

const policy = computed(() => query.data.value ?? null)

const isOwner = computed(() => session.role === 'owner')

// The audit endpoint is IsTenantAdmin-gated and 404s for anyone below that --
// there is no reason to fire a request a plain member's role will never let
// through, and rendering the panel only for the roles that can read it means
// there is nothing to hide behind a disabled state.
const isAdminOrOwner = computed(() => session.role === 'owner' || session.role === 'admin')

/** See `@/lib/policyPermissions` -- a mirror of the backend, never the control. */
const lockFor = (current: boolean) => repoScopeLock(session.role, current)

/** Which field is in flight, so only its own row shows as saving. */
const pending = ref<string | null>(null)

function save(field: keyof DataPolicyPatch, value: DataPolicyPatch[keyof DataPolicyPatch]) {
  pending.value = field
  update.mutate({ [field]: value } as DataPolicyPatch, {
    onSettled: () => {
      pending.value = null
    },
  })
}

// -- the allow list ----------------------------------------------------------
// One pattern per line. A tag editor would look better and would be a worse
// fit: these are copied out of a runbook or a ticket in bulk far more often
// than they are typed one at a time.

const draft = ref('')
const dirty = ref(false)

watch(
  policy,
  (value) => {
    // A save in flight elsewhere must not stamp on what someone is typing.
    if (value && !dirty.value) draft.value = value.repo_allow.join('\n')
  },
  { immediate: true },
)

const patterns = computed(() =>
  draft.value
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean),
)

function savePatterns() {
  pending.value = 'repo_allow'
  update.mutate(
    { repo_allow: patterns.value },
    {
      onSuccess: () => {
        dirty.value = false
      },
      onSettled: () => {
        pending.value = null
      },
    },
  )
}

const failure = computed(() => {
  const error = update.error.value
  if (!error) return ''
  if (error instanceof ApiError) {
    return error.status === 403
      ? (error.body.detail ?? OWNER_ONLY)
      : `Could not save: ${error.message}`
  }
  return 'Could not save that change.'
})

const OTHERS = [
  { key: 'collect_file_paths', label: 'File paths' },
  { key: 'hash_file_paths', label: 'File paths are hashed' },
  { key: 'collect_line_attribution', label: 'Line attribution' },
  { key: 'collect_tool_details', label: 'Tool details' },
  { key: 'collect_prompts', label: 'Prompt text' },
] as const

// -- members ------------------------------------------------------------------

const membersQuery = useMembers(slug)
const updateMember = useUpdateMember(slug)
const removeMember = useRemoveMember(slug)
const teamOptions = useTeamOptions(slug)

const ROLE_LABELS: Record<MemberRole, string> = {
  owner: 'Owner',
  admin: 'Admin',
  team_lead: 'Team lead',
  member: 'Member',
  billing: 'Billing',
}
const ALL_ROLES = Object.keys(ROLE_LABELS) as MemberRole[]

const isSelf = (member: Member) => member.user.id === session.me?.user.id

/** Only the roles this viewer could set -- plus whatever the row already
 *  holds, so a role only an owner could have *granted* still shows correctly
 *  to an admin viewing it read-only. */
function roleOptionsFor(member: Member): MemberRole[] {
  return ALL_ROLES.filter((role) => role === member.role || canSetRole(session.role, role))
}

// Per-row drafts, so editing one member's role does not touch the query cache
// (and therefore every other row) until that row is explicitly saved.
const roleDraft = reactive<Record<number, MemberRole>>({})
const teamDraft = reactive<Record<number, number | null>>({})

watch(
  () => membersQuery.data.value?.members,
  (list) => {
    for (const member of list ?? []) {
      roleDraft[member.id] = member.role
      teamDraft[member.id] = member.team?.id ?? null
    }
  },
  { immediate: true },
)

function memberIsDirty(member: Member): boolean {
  return (
    roleDraft[member.id] !== member.role || teamDraft[member.id] !== (member.team?.id ?? null)
  )
}

const memberError = ref('')

function saveMember(member: Member) {
  memberError.value = ''
  // Falls back to the committed value: `roleDraft`/`teamDraft` are only
  // undefined for a member the members list has not (yet) delivered, and
  // `saveMember` is only ever called from a rendered row for one that has.
  const role = roleDraft[member.id] ?? member.role
  const team = role === 'team_lead' ? (teamDraft[member.id] ?? null) : null
  updateMember.mutate(
    { id: member.id, role, team },
    {
      onError: (error) => {
        memberError.value =
          error instanceof ApiError
            ? (error.body.detail ?? (error.body.team as string) ?? 'Could not save that change.')
            : 'Could not save that change.'
      },
    },
  )
}

function removeMemberRow(member: Member) {
  memberError.value = ''
  // A native confirm is the one dialog primitive this screen needs -- removing
  // someone's access has no undo button here.
  if (!window.confirm(`Remove ${member.user.email} from this organisation?`)) return
  removeMember.mutate(member.id, {
    onError: (error) => {
      memberError.value =
        error instanceof ApiError
          ? (error.body.detail ?? 'Could not remove that member.')
          : 'Could not remove that member.'
    },
  })
}

// -- invitations ----------------------------------------------------------------

const invitationsQuery = useInvitations(slug)
const inviteMember = useInviteMember(slug)
const revokeInvitation = useRevokeInvitation(slug)

const inviteEmail = ref('')
const inviteRole = ref<MemberRole>('member')
const inviteError = ref('')
const inviteSent = ref(false)

const invitableRoles = computed(() => ALL_ROLES.filter((role) => canSetRole(session.role, role)))

function submitInvite() {
  inviteError.value = ''
  inviteSent.value = false
  inviteMember.mutate(
    { email: inviteEmail.value, role: inviteRole.value },
    {
      onSuccess: () => {
        inviteEmail.value = ''
        inviteRole.value = 'member'
        inviteSent.value = true
      },
      onError: (error) => {
        inviteError.value =
          error instanceof ApiError
            ? (error.body.detail ??
              (error.body.email as string) ??
              'Could not send the invitation.')
            : 'Could not send the invitation.'
      },
    },
  )
}

function revokeInvitationRow(id: number) {
  revokeInvitation.mutate(id)
}

// -- monthly close ----------------------------------------------------------------

const periodsQuery = usePeriods(slug)
const closePeriod = useClosePeriod(slug)
const rulesQuery = useAttributionRules(slug)

/** The dry-run result for `next_closable`, shown in place of the guard's own
 *  preview once someone has clicked Preview -- so the number on screen is
 *  freshly checked, not the one `GET periods` happened to return on load. */
const preview = ref<CloseCheck | null>(null)
const closeError = ref('')

/** Whether the guard, as last seen, would refuse an unforced close. The panel
 *  never offers `force` -- that stays command/operator-only (see
 *  `attribution/close.py`'s docstring) -- so this is the only gate the UI has. */
function refuses(check: CloseCheck): boolean {
  return check.open_intervals > 0 || check.late_sessions > 0
}

function previewClose(period: string) {
  closeError.value = ''
  closePeriod.mutate(
    { period, dry_run: true },
    {
      onSuccess: (result) => {
        preview.value = result as CloseCheck
      },
      onError: (error) => {
        closeError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not preview.')
            : 'Could not preview.'
      },
    },
  )
}

/** The `preview` result once someone has clicked Preview -- freshly checked,
 *  not the read `GET periods` happened to return on load -- falling back to
 *  that read while nobody has previewed yet. */
const activeCheck = computed<CloseCheck | null>(() => {
  const data = periodsQuery.data.value
  if (!data) return null
  return preview.value ?? data.next_closable.check
})

function confirmClose(period: string) {
  closeError.value = ''
  closePeriod.mutate(
    { period, dry_run: false },
    {
      onSuccess: () => {
        preview.value = null
      },
      onError: (error) => {
        closeError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not close that period.')
            : 'Could not close that period.'
      },
    },
  )
}

// -- read API keys --------------------------------------------------------------

const apiKeysQuery = useApiKeys(slug)
const createApiKey = useCreateApiKey(slug)
const revokeApiKey = useRevokeApiKey(slug)

const newKeyLabel = ref('')
const newKeyExpiryDays = ref('')
const apiKeyError = ref('')
/** Shown once, right after issue -- never fetched again, because the server
 *  never sends it again either. */
const justIssuedRaw = ref<string | null>(null)

function issueApiKey() {
  apiKeyError.value = ''
  justIssuedRaw.value = null
  createApiKey.mutate(
    {
      label: newKeyLabel.value,
      expires_in_days: newKeyExpiryDays.value ? Number(newKeyExpiryDays.value) : undefined,
    },
    {
      onSuccess: (issued) => {
        justIssuedRaw.value = issued.raw
        newKeyLabel.value = ''
        newKeyExpiryDays.value = ''
      },
      onError: (error) => {
        apiKeyError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not issue a key.')
            : 'Could not issue a key.'
      },
    },
  )
}

function revokeApiKeyRow(id: number) {
  // Same reasoning as removeMemberRow: no undo, so a confirm earns its keep.
  if (!window.confirm('Revoke this key? Anything using it stops working immediately.')) return
  revokeApiKey.mutate(id)
}
</script>

<template>
  <div>
    <PageHeader
      title="Data policy"
      :org="name"
      subtitle="What this organisation measures, and what it declines to."
      :show-range="false"
    />

    <div class="flex flex-col gap-4 p-6">
      <StateBlock :status="query.status.value" :error="query.error.value">
        <template v-if="policy">
          <p v-if="failure" class="text-sm text-critical" role="alert">{{ failure }}</p>

          <AppPanel
            title="Security"
            subtitle="Two-factor authentication, password, and the sessions signed into this
              account -- not scoped to this organisation, since one login covers every
              organisation you belong to."
          >
            <SecurityPanel />
          </AppPanel>

          <AppPanel
            title="Repository scope"
            subtitle="Developers use one machine for company work and their own projects, and the
              ingest key does not stop at the office door."
            flush
          >
            <PolicySwitch
              :model-value="policy.collect_unknown_repos"
              :locked="lockFor(policy.collect_unknown_repos)"
              :busy="pending === 'collect_unknown_repos'"
              label="Repositories outside this organisation"
              detail="Remotes belonging to nobody you have connected — a personal GitHub account,
                a client's repository, an open-source checkout. Off means the repository name,
                branch and file paths never leave the developer's machine."
              @update:model-value="save('collect_unknown_repos', $event)"
            />

            <div class="hairline" />

            <PolicySwitch
              :model-value="policy.collect_local_repos"
              :locked="lockFor(policy.collect_local_repos)"
              :busy="pending === 'collect_local_repos'"
              label="Repositories with no remote"
              detail="A local checkout that has never been pushed. It could as easily be a side
                project as a company repository nobody has pushed yet, and nothing about it says
                which."
              @update:model-value="save('collect_local_repos', $event)"
            />

            <div class="hairline" />

            <p class="px-4 py-3 max-w-prose text-sm text-muted">
              Spend from a refused repository is still counted — it reports as
              <strong class="text-strong">unattributed</strong> rather than against a repository,
              so your totals still tie out to the invoice. What is refused is the record of what
              the person was working on.
            </p>
          </AppPanel>

          <AppPanel
            title="Repositories we recognise as yours"
            :subtitle="
              policy.repo_filter_enforcing
                ? 'Derived from repositories your VCS app has reported, plus any patterns below.'
                : 'Nothing yet — so nothing is being filtered by remote.'
            "
          >
            <p
              v-if="!policy.repo_filter_enforcing"
              class="mb-3 max-w-prose rounded-md p-3 text-sm notice"
            >
              Until at least one repository or pattern is known, every remote is equally unknown
              to us, and filtering on that would hide your own repositories rather than protect
              anyone. Connect a VCS app, or add a pattern below, and the switch above starts
              deciding.
            </p>

            <div v-if="policy.repo_owners.length" class="mb-4 flex flex-wrap gap-1.5">
              <span v-for="owner in policy.repo_owners" :key="owner" class="chip mono">
                {{ owner }}
              </span>
            </div>

            <label class="block text-sm text-muted" for="repo-allow">
              Additional patterns, one per line. For a repository no pull request has reported
              yet, or a fork whose owner is a person rather than the organisation.
            </label>
            <textarea
              id="repo-allow"
              v-model="draft"
              class="field mono mt-2"
              rows="4"
              spellcheck="false"
              placeholder="github.com/acme/*&#10;gitlab.acme.com/*"
              :disabled="!isOwner"
              @input="dirty = true"
            />

            <div class="mt-2 flex items-center gap-3">
              <AppButton
                variant="primary"
                :disabled="!isOwner || !dirty"
                :loading="pending === 'repo_allow'"
                @click="savePatterns"
              >
                Save patterns
              </AppButton>
              <span v-if="!isOwner" class="text-sm text-faint">
                Adding a pattern only ever includes more repositories, so it is an owner action.
              </span>
              <span v-else-if="dirty" class="text-sm text-faint">
                {{ patterns.length }} pattern{{ patterns.length === 1 ? '' : 's' }}
              </span>
            </div>
          </AppPanel>

          <AppPanel
            title="Everything else this organisation collects"
            subtitle="Changed by an owner. Shown to everyone, because a rule that suppresses your
              own numbers should not require asking an admin what it says."
            flush
          >
            <dl class="facts">
              <div class="fact">
                <dt>Reporting</dt>
                <dd>
                  {{
                    policy.reporting_granularity === 'individual' ? 'Per developer' : 'Team only'
                  }}
                  <span class="text-muted">
                    · groups below {{ policy.min_group_size }} are withheld
                  </span>
                </dd>
              </div>
              <div v-for="item in OTHERS" :key="item.key" class="fact">
                <dt>{{ item.label }}</dt>
                <dd :class="policy[item.key] ? 'text-strong' : 'text-muted'">
                  {{ policy[item.key] ? 'Collected' : 'Not collected' }}
                </dd>
              </div>
              <div class="fact">
                <dt>Retention</dt>
                <dd>
                  {{ policy.raw_event_retention_days }} days raw
                  <span class="text-muted"
                    >· {{ policy.rollup_retention_days }} days rollups</span
                  >
                </dd>
              </div>
              <div v-if="policy.lawful_basis_note" class="fact">
                <dt>Lawful basis</dt>
                <dd class="whitespace-pre-line">{{ policy.lawful_basis_note }}</dd>
              </div>
              <div v-if="policy.works_council_approved_at" class="fact">
                <dt>Works council</dt>
                <dd>Approved {{ policy.works_council_approved_at.slice(0, 10) }}</dd>
              </div>
            </dl>
          </AppPanel>
        </template>
      </StateBlock>

      <AppPanel title="Members" subtitle="Everyone with access to this organisation." flush>
        <StateBlock :status="membersQuery.status.value" :error="membersQuery.error.value">
          <p v-if="memberError" class="px-4 pt-3 text-sm text-critical" role="alert">
            {{ memberError }}
          </p>
          <table v-if="membersQuery.data.value" class="w-full text-sm">
            <thead>
              <tr class="text-left text-muted">
                <th class="th">Email</th>
                <th class="th">Name</th>
                <th class="th">Role</th>
                <th class="th">Team</th>
                <th class="th"></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="member in membersQuery.data.value.members" :key="member.id" class="row">
                <td class="td text-strong">
                  {{ member.user.email }}
                  <span v-if="isSelf(member)" class="text-faint"> · you</span>
                </td>
                <td class="td">{{ member.user.display_name || '—' }}</td>
                <td class="td">
                  <select
                    v-model="roleDraft[member.id]"
                    class="member-field role-select"
                    :disabled="!canTouchMember(session.role, member.role, isSelf(member))"
                  >
                    <option v-for="role in roleOptionsFor(member)" :key="role" :value="role">
                      {{ ROLE_LABELS[role] }}
                    </option>
                  </select>
                </td>
                <td class="td">
                  <select
                    v-if="roleDraft[member.id] === 'team_lead'"
                    v-model="teamDraft[member.id]"
                    class="member-field team-select"
                    :disabled="!canTouchMember(session.role, member.role, isSelf(member))"
                  >
                    <option :value="null">Choose a team…</option>
                    <option
                      v-for="team in teamOptions.data.value?.teams ?? []"
                      :key="team.id"
                      :value="team.id"
                    >
                      {{ team.name }}
                    </option>
                  </select>
                  <span v-else class="text-faint">—</span>
                </td>
                <td class="td">
                  <div class="flex items-center justify-end gap-2">
                    <AppButton
                      v-if="memberIsDirty(member)"
                      variant="primary"
                      size="sm"
                      :loading="updateMember.isPending.value"
                      @click="saveMember(member)"
                    >
                      Save
                    </AppButton>
                    <AppButton
                      variant="danger"
                      size="sm"
                      :disabled="!canTouchMember(session.role, member.role, isSelf(member))"
                      :loading="removeMember.isPending.value"
                      @click="removeMemberRow(member)"
                    >
                      Remove
                    </AppButton>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </StateBlock>
      </AppPanel>

      <AppPanel
        v-if="isAdminOrOwner"
        title="Invitations"
        subtitle="Invite someone to join this organisation, or revoke an offer that has not been
          accepted yet."
      >
        <form class="flex flex-wrap items-end gap-3" @submit.prevent="submitInvite">
          <div>
            <label class="label" for="invite-email">Email</label>
            <input
              id="invite-email"
              v-model="inviteEmail"
              type="email"
              class="member-field"
              required
              placeholder="colleague@company.com"
            />
          </div>
          <div>
            <label class="label" for="invite-role">Role</label>
            <select id="invite-role" v-model="inviteRole" class="member-field">
              <option v-for="role in invitableRoles" :key="role" :value="role">
                {{ ROLE_LABELS[role] }}
              </option>
            </select>
          </div>
          <AppButton variant="primary" type="submit" :loading="inviteMember.isPending.value">
            Send invitation
          </AppButton>
        </form>
        <p v-if="inviteError" class="mt-2 text-sm text-critical" role="alert">
          {{ inviteError }}
        </p>
        <p v-else-if="inviteSent" class="mt-2 text-sm text-muted">Invitation sent.</p>

        <div class="hairline my-4" />

        <StateBlock :status="invitationsQuery.status.value" :error="invitationsQuery.error.value">
          <p
            v-if="
              invitationsQuery.data.value && invitationsQuery.data.value.invitations.length === 0
            "
            class="text-sm text-faint"
          >
            No pending invitations.
          </p>
          <ul v-else-if="invitationsQuery.data.value" class="flex flex-col gap-2">
            <li
              v-for="invitation in invitationsQuery.data.value.invitations"
              :key="invitation.id"
              class="flex items-center justify-between gap-3 text-sm"
            >
              <span>
                {{ invitation.email }}
                <span class="text-faint">· {{ ROLE_LABELS[invitation.role] }}</span>
              </span>
              <AppButton
                variant="secondary"
                size="sm"
                :loading="revokeInvitation.isPending.value"
                @click="revokeInvitationRow(invitation.id)"
              >
                Revoke
              </AppButton>
            </li>
          </ul>
        </StateBlock>
      </AppPanel>

      <FeatureGate v-if="isAdminOrOwner" name="organizations:api-keys">
        <AppPanel
          title="API keys"
          subtitle="Read-only credentials for a BI tool. Anything issued here can read this
          organisation's analytics and nothing else."
        >
          <form
            v-if="isOwner"
            class="flex flex-wrap items-end gap-3"
            @submit.prevent="issueApiKey"
          >
            <div>
              <label class="label" for="key-label">Label</label>
              <input
                id="key-label"
                v-model="newKeyLabel"
                type="text"
                class="member-field"
                required
                placeholder="Metabase"
              />
            </div>
            <div>
              <label class="label" for="key-expiry">Expires in (days)</label>
              <input
                id="key-expiry"
                v-model="newKeyExpiryDays"
                type="number"
                min="1"
                class="member-field"
                placeholder="Never"
              />
            </div>
            <AppButton variant="primary" type="submit" :loading="createApiKey.isPending.value">
              Create key
            </AppButton>
          </form>
          <p v-if="apiKeyError" class="mt-2 text-sm text-critical" role="alert">
            {{ apiKeyError }}
          </p>

          <div v-if="justIssuedRaw" class="mt-3 raw-key-box">
            <code class="mono">{{ justIssuedRaw }}</code>
            <CopyButton :text="justIssuedRaw" label="Copy key" />
            <p class="mt-1 text-sm text-critical">
              This is shown once and will not be shown again — copy it now.
            </p>
          </div>

          <div class="hairline my-4" />

          <StateBlock :status="apiKeysQuery.status.value" :error="apiKeysQuery.error.value">
            <p
              v-if="apiKeysQuery.data.value && apiKeysQuery.data.value.keys.length === 0"
              class="text-sm text-faint"
            >
              No keys issued.
            </p>
            <ul v-else-if="apiKeysQuery.data.value" class="flex flex-col gap-2">
              <li
                v-for="key in apiKeysQuery.data.value.keys"
                :key="key.id"
                class="flex items-center justify-between gap-3 text-sm"
              >
                <span>
                  <span class="text-strong">{{ key.label }}</span>
                  <span class="text-faint mono"> · {{ key.prefix }}…</span>
                  <span v-if="key.revoked_at" class="text-faint"> · revoked</span>
                  <span v-else-if="key.expires_at" class="text-faint">
                    · expires {{ key.expires_at.slice(0, 10) }}
                  </span>
                </span>
                <AppButton
                  v-if="isOwner && !key.revoked_at"
                  variant="secondary"
                  size="sm"
                  :loading="revokeApiKey.isPending.value"
                  @click="revokeApiKeyRow(key.id)"
                >
                  Revoke
                </AppButton>
              </li>
            </ul>
          </StateBlock>
        </AppPanel>
        <template #locked></template>
      </FeatureGate>

      <AppPanel
        v-if="isAdminOrOwner"
        title="Code hosts"
        subtitle="Connect GitHub, GitLab or Bitbucket so pull requests start arriving. Owners and
          admins only — a credential is a write to a secret store, not a data-policy choice."
      >
        <p v-if="connectedBanner" class="mb-3 max-w-prose rounded-md p-3 text-sm notice">
          Connected {{ connectedBanner }}. Repositories will appear here shortly.
        </p>
        <InstallationsPanel :slug="slug" />
      </AppPanel>

      <AppPanel
        title="Reconciliation"
        subtitle="Derived cost against what the vendor actually billed, by provider. This is
          where a pricing-table error shows up as a gap rather than a wrong headline."
      >
        <StateBlock :status="reconciliation.status.value" :error="reconciliation.error.value">
          <div v-if="reconciliation.data.value" class="max-w-2xl text-sm text-muted">
            <table class="w-full text-sm">
              <thead>
                <tr class="text-left text-muted">
                  <th class="th">Provider</th>
                  <th class="th num">Derived</th>
                  <th class="th num">Vendor</th>
                  <th class="th num">Drift</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in reconciliation.data.value.providers"
                  :key="row.provider"
                  class="row"
                >
                  <td class="td text-strong">
                    {{ row.provider }}
                    <span v-if="row.provisional" class="text-faint"> · provisional</span>
                  </td>
                  <td class="td num">
                    {{
                      row.derived_micros === null ? '—' : formatUsd(micros(row.derived_micros))
                    }}
                  </td>
                  <td class="td num">
                    {{ row.vendor_micros === null ? '—' : formatUsd(micros(row.vendor_micros)) }}
                  </td>
                  <td class="td num">
                    <template v-if="row.delta_micros === null">—</template>
                    <template v-else>{{ formatUsd(micros(row.delta_micros)) }}</template>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </StateBlock>
      </AppPanel>

      <AppPanel
        title="Closed periods"
        subtitle="An immutable monthly close. Once a month is closed its numbers stop moving --
          a correction is appended as a restatement, never a rewrite, so what finance signed
          off on stays exactly what they signed off on."
      >
        <StateBlock :status="periodsQuery.status.value" :error="periodsQuery.error.value">
          <template v-if="periodsQuery.data.value">
            <p
              v-if="periodsQuery.data.value.periods.length === 0"
              class="mb-3 text-sm text-faint"
            >
              Nothing closed yet.
            </p>
            <table v-else class="w-full text-sm">
              <thead>
                <tr class="text-left text-muted">
                  <th class="th">Period</th>
                  <th class="th">Closed</th>
                  <th class="th">Ruleset</th>
                  <th class="th num">Signed total</th>
                  <th class="th num">Current ledger</th>
                  <th class="th num">Restatements</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in periodsQuery.data.value.periods" :key="row.period" class="row">
                  <td class="td text-strong mono">{{ row.period }}</td>
                  <td class="td">
                    {{ row.closed_at.slice(0, 10) }}
                    <span v-if="row.closed_by" class="text-faint"> · {{ row.closed_by }}</span>
                  </td>
                  <td class="td">v{{ row.ruleset_version }}</td>
                  <td class="td num"><MetricValue :metric="row.cost_usd_derived_micros" /></td>
                  <td class="td num"><MetricValue :metric="row.ledger_total_micros" /></td>
                  <td class="td num">{{ row.restatements }}</td>
                </tr>
              </tbody>
            </table>

            <div v-if="isOwner" class="hairline my-4" />

            <div v-if="isOwner" class="close-next">
              <p class="text-sm text-strong">
                Next closable:
                <span class="mono">{{ periodsQuery.data.value.next_closable.period }}</span>
              </p>
              <dl v-if="activeCheck" class="facts mt-2">
                <div class="fact">
                  <dt>Open session intervals</dt>
                  <dd>{{ activeCheck.open_intervals }}</dd>
                </div>
                <div class="fact">
                  <dt>Recently active sessions</dt>
                  <dd>{{ activeCheck.late_sessions }}</dd>
                </div>
                <div class="fact">
                  <dt>Ledger preview</dt>
                  <dd>{{ formatUsd(micros(activeCheck.ledger_preview_micros)) }}</dd>
                </div>
              </dl>
              <p v-if="activeCheck && refuses(activeCheck)" class="mt-2 text-sm text-critical">
                Not ready to close: sessions are still open or arrived too recently. Give sleeping
                laptops a few more days to sync.
              </p>
              <p v-if="closeError" class="mt-2 text-sm text-critical" role="alert">
                {{ closeError }}
              </p>
              <div class="mt-3 flex items-center gap-2">
                <AppButton
                  variant="secondary"
                  size="sm"
                  :loading="closePeriod.isPending.value"
                  @click="previewClose(periodsQuery.data.value.next_closable.period)"
                >
                  Preview
                </AppButton>
                <AppButton
                  variant="primary"
                  size="sm"
                  :disabled="!activeCheck || refuses(activeCheck)"
                  :loading="closePeriod.isPending.value"
                  @click="confirmClose(periodsQuery.data.value.next_closable.period)"
                >
                  Close
                </AppButton>
              </div>
            </div>
          </template>
        </StateBlock>
      </AppPanel>

      <AppPanel
        title="Attribution rules"
        subtitle="The ladder that decides which pull request a session's spend lands on,
          strongest match first."
      >
        <StateBlock :status="rulesQuery.status.value" :error="rulesQuery.error.value">
          <details v-if="rulesQuery.data.value">
            <summary class="cursor-pointer text-sm text-strong">
              v{{ rulesQuery.data.value.version }} · effective
              {{ rulesQuery.data.value.effective_from.slice(0, 10) }}
              <span v-if="rulesQuery.data.value.note" class="text-faint">
                · {{ rulesQuery.data.value.note }}</span
              >
            </summary>
            <table class="w-full text-sm mt-3">
              <thead>
                <tr class="text-left text-muted">
                  <th class="th">#</th>
                  <th class="th">Method</th>
                  <th class="th">Grade</th>
                  <th class="th num">Confidence</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="rule in rulesQuery.data.value.rules" :key="rule.position" class="row">
                  <td class="td">{{ rule.position }}</td>
                  <td class="td mono">{{ rule.method || '—' }}</td>
                  <td class="td">{{ rule.grade }}</td>
                  <td class="td num">{{ rule.confidence }}</td>
                </tr>
              </tbody>
            </table>
          </details>
        </StateBlock>
      </AppPanel>

      <AppPanel
        v-if="isOwner"
        title="Billing"
        subtitle="Plan, seats measured this month against what is included, and the
          subscription's status. Owners only, the same level the data policy above requires."
      >
        <BillingPanel :slug="slug" />
      </AppPanel>

      <!-- Cloud-only identity and compliance surfaces. Each is a placeholder:
           the open build has no configuration UI behind any of these flags at
           all, so FeatureGate's default locked panel -- naming what the flag
           unlocks -- is the entire panel, not a fallback in front of one. -->
      <AppPanel
        v-if="isAdminOrOwner"
        title="Single sign-on"
        subtitle="Let members sign in through your identity provider (SAML or OIDC) instead of a
          password."
      >
        <FeatureGate name="organizations:sso" title="Single sign-on" />
      </AppPanel>

      <AppPanel
        v-if="isAdminOrOwner"
        title="SCIM provisioning"
        subtitle="Create, update and deactivate accounts automatically from your identity
          provider, instead of inviting each member by hand."
      >
        <FeatureGate name="organizations:scim" title="SCIM provisioning" />
      </AppPanel>

      <AppPanel
        v-if="isOwner"
        title="Extended retention"
        subtitle="Keep raw events and rollups for longer than the default retention window."
      >
        <FeatureGate name="organizations:extended-retention" title="Extended retention" />
      </AppPanel>

      <AppPanel
        v-if="isOwner"
        title="White-label"
        subtitle="Replace Tokenomics's own branding in the product and in outbound email with your
          organisation's."
      >
        <FeatureGate name="organizations:white-label" title="White-label" />
      </AppPanel>

      <AppPanel
        v-if="isAdminOrOwner"
        title="Notifications"
        subtitle="A weekly digest and budget alerts by email, webhook or Slack. Admins and
          owners only -- a notification target is a delivery credential, not a reporting choice."
      >
        <NotificationsPanel :slug="slug" />
      </AppPanel>

      <AppPanel
        v-if="isAdminOrOwner"
        title="Vendor plans"
        subtitle="What you pay a vendor for a subscription -- seats, price, and the cycle reset
          day. The Seats page shows each plan's cycle standing built from this."
      >
        <VendorPlansPanel :slug="slug" />
      </AppPanel>

      <AppPanel
        v-if="isAdminOrOwner"
        title="Audit trail"
        subtitle="Every policy change, invitation, key rotation and identity edit, with who made
          it and what changed. Read-only here -- there is nothing to configure, only to answer
          the question a DPA or works council eventually asks."
      >
        <AuditLog :slug="slug" />
      </AppPanel>
    </div>
  </div>
</template>

<style scoped>
.hairline {
  height: 1px;
  background: rgb(var(--line-rgb) / 0.6);
}

.notice {
  background: rgb(var(--info-rgb) / 0.08);
  box-shadow: inset 0 0 0 1px rgb(var(--info-rgb) / 0.25);
  color: var(--ink);
}

.chip {
  padding: 2px 7px;
  border-radius: var(--r-xs);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
  color: var(--ink);
  font-size: var(--fs-sm);
}

.field {
  width: 100%;
  max-width: 34rem;
  padding: 7px 9px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-base);
  resize: vertical;
}
.field:focus {
  outline: 2px solid rgb(var(--accent-rgb) / 0.45);
  outline-offset: -1px;
}
.field:disabled {
  background: var(--surface-inset);
  color: var(--ink-muted);
}

.label {
  display: block;
  margin-bottom: 4px;
  color: var(--ink-muted);
  font-size: var(--fs-sm);
  font-weight: 500;
}

.member-field {
  height: var(--control-h-md, 32px);
  padding: 0 8px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
}
.member-field:disabled {
  background: var(--surface-inset);
  color: var(--ink-muted);
  box-shadow: inset 0 0 0 1px var(--line);
}

.raw-key-box {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  box-shadow: inset 0 0 0 1px var(--line);
}
.raw-key-box p {
  flex-basis: 100%;
}

.facts {
  display: grid;
  grid-template-columns: minmax(9rem, max-content) 1fr;
}

.fact {
  display: contents;
}
.fact > dt,
.fact > dd {
  padding: 9px 16px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.55);
  font-size: var(--fs-base);
}
.fact > dt {
  color: var(--ink-muted);
}
.facts > .fact:last-child > dt,
.facts > .fact:last-child > dd {
  border-bottom: none;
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
  height: var(--row-h);
  padding: 0 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.6);
}
</style>
