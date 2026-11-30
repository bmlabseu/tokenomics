/* Routes, and the one guard that decides whether a screen may render.
 *
 * The organisation travels as `?org=`, like every other piece of view state, so
 * a link pasted into a thread reproduces exactly what the sharer was looking at
 * even if the reader's own active organisation is a different one. */

import {
  createRouter,
  createWebHistory,
  type RouteLocationNormalized,
  type RouteRecordRaw,
} from 'vue-router'

import { useSessionStore } from '@/stores/session'

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/LoginView.vue'),
    meta: { public: true, chrome: false },
  },
  {
    path: '/signup',
    name: 'signup',
    component: () => import('@/views/SignupView.vue'),
    meta: { public: true, chrome: false },
  },
  {
    // Not public: an unauthenticated visitor needs to sign in or sign up
    // first, and the guard below already knows how to send them there with
    // `?next=` preserved -- accepting the invite is what happens once they
    // are back, not a step before it.
    path: '/accept-invite',
    name: 'accept-invite',
    component: () => import('@/views/AcceptInviteView.vue'),
    meta: { chrome: false },
  },
  {
    // The shape an invitation email could plausibly link to instead of
    // `/accept-invite?token=...` -- kept as an alias rather than a second
    // view, so there is exactly one place that redeems a token.
    path: '/invite/:token',
    // Method shorthand, not an arrow function assigned to the property: a
    // bare arrow function here is checked contravariantly against
    // vue-router's broad `RouteLocationGeneric` parameter and rejects the
    // narrower `params.token` access below, where shorthand method syntax is
    // checked bivariantly and accepts it.
    redirect(to) {
      return { name: 'accept-invite', query: { token: String(to.params.token) } }
    },
  },
  { path: '/', redirect: { name: 'overview' } },
  { path: '/overview', name: 'overview', component: () => import('@/views/OverviewView.vue') },
  {
    path: '/repositories',
    name: 'repositories',
    component: () => import('@/views/RepositoriesView.vue'),
  },
  {
    // repo_key contains slashes, so it takes the rest of the path.
    path: '/repositories/:repoKey(.*)',
    name: 'repository-detail',
    component: () => import('@/views/SubjectDetailView.vue'),
  },
  {
    path: '/pull-requests/:number(\\d+)/:repoKey(.*)',
    name: 'pull-request-detail',
    component: () => import('@/views/SubjectDetailView.vue'),
  },
  {
    path: '/sessions/:sessionId',
    name: 'session-detail',
    component: () => import('@/views/SessionDetailView.vue'),
  },
  {
    path: '/pull-requests',
    name: 'pull-requests',
    component: () => import('@/views/PullRequestsView.vue'),
  },
  {
    path: '/developers',
    name: 'developers',
    component: () => import('@/views/DevelopersView.vue'),
  },
  {
    // The other subject in docs/subject-model.md: a declared production
    // agent, not an inferred person. Its own route rather than a tab on
    // /developers because the two share almost nothing -- see that doc.
    path: '/agents',
    name: 'agents',
    component: () => import('@/views/AgentsView.vue'),
  },
  {
    path: '/models',
    name: 'models',
    component: () => import('@/views/ModelsView.vue'),
  },
  {
    path: '/identity',
    name: 'identity',
    component: () => import('@/views/IdentityView.vue'),
  },
  { path: '/teams', name: 'teams', component: () => import('@/views/TeamsView.vue') },
  {
    path: '/recommendations',
    name: 'recommendations',
    component: () => import('@/views/RecommendationsView.vue'),
  },
  { path: '/seats', name: 'seats', component: () => import('@/views/SeatsView.vue') },
  {
    path: '/connectors',
    name: 'connectors',
    component: () => import('@/views/ConnectorsView.vue'),
  },
  { path: '/setup', name: 'setup', component: () => import('@/views/OnboardingView.vue') },
  { path: '/settings', name: 'settings', component: () => import('@/views/SettingsView.vue') },
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/views/NotFoundView.vue'),
  },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior: () => ({ top: 0 }),
})

function orgOf(route: RouteLocationNormalized): string | null {
  const raw = route.query.org
  const value = Array.isArray(raw) ? raw[0] : raw
  return typeof value === 'string' && value ? value : null
}

router.beforeEach(async (to) => {
  const session = useSessionStore()
  if (!session.loaded) await session.load()

  if (to.meta.public) {
    return session.isAuthenticated && to.name === 'login' ? { name: 'overview' } : true
  }

  if (!session.isAuthenticated) {
    return { name: 'login', query: { next: to.fullPath } }
  }

  // Stamp the active organisation onto the URL once, so every link copied out
  // of the address bar from here carries it.
  if (!orgOf(to) && session.activeTenant) {
    return { ...to, query: { ...to.query, org: session.activeTenant.slug } }
  }
  return true
})
