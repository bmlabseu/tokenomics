<script setup lang="ts">
/* The frame: a rail of grouped, iconed navigation with the organisation on top
 * and the signed-in user at the foot, then the view. The rail is 220px because
 * the longest label is "Recommendations" plus its icon -- wider is space taken
 * from the table, which is the product. */
import {
  Bot,
  ChevronsUpDown,
  Cpu,
  Fingerprint,
  FolderGit2,
  GitPullRequest,
  LayoutDashboard,
  Lightbulb,
  LogOut,
  Monitor,
  Moon,
  Plug,
  ShieldCheck,
  SquareTerminal,
  Sun,
  Ticket,
  Users,
  UsersRound,
} from '@lucide/vue'
import { computed, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { useSessionStore } from '@/stores/session'
import { useThemeStore } from '@/stores/theme'

import AppMark from './AppMark.vue'

// `adminOnly` is a rendering hint, never the control: the identity console's
// endpoints are `IsTenantAdmin`-gated on the backend, and a team_lead who
// pastes the URL anyway gets the view's own "Admins only" state, not a 403
// that reads as a bug.
const SECTIONS = [
  {
    label: 'Analytics',
    items: [
      { name: 'overview', label: 'Overview', icon: LayoutDashboard, adminOnly: false },
      { name: 'pull-requests', label: 'Pull requests', icon: GitPullRequest, adminOnly: false },
      { name: 'repositories', label: 'Repositories', icon: FolderGit2, adminOnly: false },
      { name: 'developers', label: 'Developers', icon: Users, adminOnly: false },
      { name: 'teams', label: 'Teams', icon: UsersRound, adminOnly: false },
      { name: 'agents', label: 'Agents', icon: Bot, adminOnly: false },
      { name: 'models', label: 'Models', icon: Cpu, adminOnly: false },
      { name: 'recommendations', label: 'Recommendations', icon: Lightbulb, adminOnly: false },
    ],
  },
  {
    label: 'Manage',
    items: [
      { name: 'seats', label: 'Seats', icon: Ticket, adminOnly: false },
      { name: 'connectors', label: 'Connectors', icon: Plug, adminOnly: false },
      { name: 'setup', label: 'Agent setup', icon: SquareTerminal, adminOnly: false },
      { name: 'identity', label: 'Identity', icon: Fingerprint, adminOnly: true },
      { name: 'settings', label: 'Data policy', icon: ShieldCheck, adminOnly: false },
    ],
  },
] as const

const THEME = {
  system: { label: 'Theme: system', icon: Monitor },
  light: { label: 'Theme: light', icon: Sun },
  dark: { label: 'Theme: dark', icon: Moon },
} as const

const route = useRoute()
const router = useRouter()
const session = useSessionStore()
const theme = useThemeStore()

const currentOrg = computed(() => {
  const raw = route.query.org
  const value = Array.isArray(raw) ? raw[0] : raw
  return typeof value === 'string' ? value : (session.activeTenant?.slug ?? '')
})

const currentOrgName = computed(
  () =>
    session.memberships.find((m) => m.tenant.slug === currentOrg.value)?.tenant.name ??
    session.activeTenant?.name ??
    'Tokenomics',
)

const isAdmin = computed(() => session.role === 'owner' || session.role === 'admin')
const visibleSections = computed(() =>
  SECTIONS.map((section) => ({
    ...section,
    items: section.items.filter((item) => !item.adminOnly || isAdmin.value),
  })),
)

// Carrying `?org` through navigation is what keeps a shared link pointed at the
// organisation it was shared from.
const linkQuery = computed(() => (currentOrg.value ? { org: currentOrg.value } : {}))

const email = computed(() => session.me?.user.email ?? '')
const themeEntry = computed(() => THEME[theme.choice])

const switchError = ref('')

async function switchOrg(event: Event) {
  const select = event.target as HTMLSelectElement
  const slug = select.value
  switchError.value = ''
  try {
    await session.switchTenant(slug)
  } catch (error) {
    // The select already shows the new org; put it back so the rail never
    // names an organisation the page is not showing.
    select.value = currentOrg.value
    switchError.value = error instanceof Error ? error.message : 'Could not switch organisation'
    return
  }
  await router.replace({ query: { ...route.query, org: slug } })
}

async function signOut() {
  await session.signOut()
  await router.push({ path: '/login' })
}
</script>

<template>
  <div class="grid min-h-dvh grid-cols-[220px_1fr]">
    <aside class="rail">
      <div class="org">
        <span class="org-badge">{{ currentOrgName.charAt(0).toUpperCase() }}</span>
        <span class="min-w-0 flex-1 truncate">{{ currentOrgName }}</span>
        <template v-if="session.memberships.length > 1">
          <ChevronsUpDown class="h-3.5 w-3.5 flex-none text-faint" aria-hidden="true" />
          <!-- The native select sits invisibly over the badge: the look is
               custom, the keyboard and screen-reader behaviour is the browser's. -->
          <select
            class="org-select"
            :value="currentOrg"
            aria-label="Organisation"
            @change="switchOrg"
          >
            <option
              v-for="membership in session.memberships"
              :key="membership.tenant.slug"
              :value="membership.tenant.slug"
            >
              {{ membership.tenant.name }}
            </option>
          </select>
        </template>
      </div>
      <p v-if="switchError" class="switch-error" role="alert">{{ switchError }}</p>

      <nav class="mt-3 flex flex-col">
        <template v-for="section in visibleSections" :key="section.label">
          <p class="section">{{ section.label }}</p>
          <RouterLink
            v-for="item in section.items"
            :key="item.name"
            :to="{ name: item.name, query: linkQuery }"
            class="nav-item"
            :class="{ active: route.name === item.name }"
          >
            <component :is="item.icon" class="nav-icon" aria-hidden="true" />
            {{ item.label }}
          </RouterLink>
        </template>
      </nav>

      <div class="foot">
        <RouterLink :to="{ name: 'overview', query: linkQuery }" class="brand">
          <AppMark class="h-4 w-4" />
          <span>Tokenomics</span>
        </RouterLink>
        <div class="user">
          <span class="avatar" aria-hidden="true">{{ email.slice(0, 2).toUpperCase() }}</span>
          <span class="min-w-0 flex-1 truncate text-sm text-muted" :title="email">{{
            email
          }}</span>
          <button
            type="button"
            class="icon-btn"
            :title="themeEntry.label"
            :aria-label="themeEntry.label"
            @click="theme.cycle()"
          >
            <component :is="themeEntry.icon" class="h-4 w-4" aria-hidden="true" />
          </button>
          <button
            type="button"
            class="icon-btn"
            title="Sign out"
            aria-label="Sign out"
            @click="signOut"
          >
            <LogOut class="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      </div>
    </aside>

    <main class="min-w-0">
      <slot />
    </main>
  </div>
</template>

<style scoped>
.rail {
  display: flex;
  flex-direction: column;
  padding: 12px 10px 10px;
  border-right: 1px solid var(--line);
  background: var(--surface-inset);
  /* Pinned to the viewport: the page scrolls, the rail does not. Sticky
   * rather than fixed so the grid column keeps its width without a spacer;
   * its own overflow guard covers short windows with the full nav open. */
  position: sticky;
  top: 0;
  height: 100dvh;
  overflow-y: auto;
}

.org {
  position: relative;
  display: flex;
  align-items: center;
  gap: 9px;
  height: 36px;
  padding: 0 8px;
  border-radius: var(--r-md);
  color: var(--ink-strong);
  font-size: var(--fs-md);
  font-weight: 560;
}
.org:hover {
  background: rgb(var(--ink-strong-rgb) / 0.05);
}
.org-badge {
  display: grid;
  place-items: center;
  flex: none;
  width: 22px;
  height: 22px;
  border-radius: var(--r-sm);
  background: var(--accent);
  color: var(--accent-ink);
  font-size: var(--fs-sm);
  font-weight: 600;
}
.switch-error {
  margin: 4px 8px 0;
  color: var(--critical);
  font-size: var(--fs-xs);
}
.org-select {
  position: absolute;
  inset: 0;
  opacity: 0;
  cursor: pointer;
}
.org:focus-within {
  box-shadow: var(--focus-ring);
}

.section {
  padding: 14px 10px 6px;
  color: var(--ink-faint);
  font-size: var(--fs-xs);
  font-weight: 500;
}

.nav-item {
  height: 32px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 10px;
  border-radius: var(--r-md);
  color: var(--ink-muted);
  font-size: var(--fs-md);
  transition:
    background-color 120ms,
    color 120ms;
}
.nav-icon {
  width: 16px;
  height: 16px;
  flex: none;
  stroke-width: 1.9;
}
.nav-item:hover {
  background: rgb(var(--ink-strong-rgb) / 0.05);
  color: var(--ink-strong);
}
.nav-item.active {
  background: rgb(var(--ink-strong-rgb) / 0.08);
  color: var(--ink-strong);
  font-weight: 500;
}

.foot {
  margin-top: auto;
  padding-top: 16px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 0 10px;
  color: var(--ink-faint);
  font-family: var(--ff-display);
  font-size: var(--fs-sm);
  font-weight: 600;
}
.user {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px;
  border-top: 1px solid var(--line);
}
.avatar {
  display: grid;
  place-items: center;
  flex: none;
  width: 26px;
  height: 26px;
  border-radius: 999px;
  background: rgb(var(--accent-rgb) / 0.18);
  color: var(--accent-quiet);
  font-size: 10px;
  font-weight: 600;
}
.icon-btn {
  display: grid;
  place-items: center;
  flex: none;
  width: 26px;
  height: 26px;
  border-radius: var(--r-sm);
  color: var(--ink-faint);
}
.icon-btn:hover {
  background: rgb(var(--ink-strong-rgb) / 0.06);
  color: var(--ink-strong);
}
</style>
