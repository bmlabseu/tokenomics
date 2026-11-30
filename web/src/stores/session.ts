/* Who is signed in, and which organisation they are looking at.
 *
 * `/api/v1/me` is the single bootstrap call: identity, memberships, active
 * tenant and resolved feature flags in one round trip, so no screen has to
 * assemble that itself. */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { ApiError, api } from '@/api/client'
import type { MeResponse, Role } from '@/api/types'

export const useSessionStore = defineStore('session', () => {
  const me = ref<MeResponse | null>(null)
  const loading = ref(false)
  const loaded = ref(false)
  /** Set only when the bootstrap failed for a reason other than "signed out". */
  const error = ref<unknown>(null)

  const isAuthenticated = computed(() => me.value !== null)
  const memberships = computed(() => me.value?.memberships ?? [])
  const activeTenant = computed(() => me.value?.active_tenant ?? null)
  const role = computed<Role | null>(() => me.value?.role ?? null)
  const features = computed(() => me.value?.features ?? {})

  /** Roles that can resolve individuals, mirroring `Scope.individuals_allowed`.
   *  A hint for what to render, never a control -- the backend decides. */
  const canSeeIndividuals = computed(
    () => role.value === 'owner' || role.value === 'admin' || role.value === 'team_lead',
  )

  function hasFeature(name: string): boolean {
    return features.value[name] === true
  }

  /** Never throws. This runs inside the router guard, where a rejection leaves
   *  navigation hanging and the app renders nothing at all -- so an unreachable
   *  API has to arrive as "not signed in, and here is why" rather than as a
   *  blank page. */
  async function load(): Promise<MeResponse | null> {
    if (loading.value) return me.value
    loading.value = true
    error.value = null
    try {
      me.value = await api.get<MeResponse>('/me')
    } catch (caught) {
      me.value = null
      error.value = caught instanceof ApiError && caught.isUnauthenticated ? null : caught
    } finally {
      loading.value = false
      loaded.value = true
    }
    return me.value
  }

  /** Switching organisations is a POST because it writes the session -- the
   *  slug is checked against memberships, so it selects a view rather than
   *  granting one. */
  async function switchTenant(slug: string) {
    me.value = await api.post<MeResponse>('/me', { active_tenant: slug })
  }

  function clear() {
    me.value = null
    loaded.value = false
    error.value = null
  }

  /** Ends the server session, then clears local state either way -- a signed-out
   *  UI pointing at a dead cookie beats a signed-in UI pointing at one. */
  async function signOut() {
    try {
      await api.post('/auth/logout', {})
    } finally {
      clear()
    }
  }

  return {
    me,
    loading,
    loaded,
    error,
    isAuthenticated,
    memberships,
    activeTenant,
    role,
    features,
    canSeeIndividuals,
    hasFeature,
    load,
    switchTenant,
    signOut,
    clear,
  }
})
