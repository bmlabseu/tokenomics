/* Which organisation this screen is reading.
 *
 * `?org=` wins over the session's active tenant so a shared link renders the
 * sharer's view. It is not an authorisation decision -- the backend resolves
 * the slug against the caller's memberships and answers 404 either way. */

import { computed } from 'vue'
import { useRoute } from 'vue-router'

import { useSessionStore } from '@/stores/session'

export function useTenant() {
  const route = useRoute()
  const session = useSessionStore()

  const slug = computed(() => {
    const raw = route.query.org
    const fromUrl = Array.isArray(raw) ? raw[0] : raw
    if (typeof fromUrl === 'string' && fromUrl) return fromUrl
    return session.activeTenant?.slug ?? ''
  })

  const name = computed(
    () =>
      session.memberships.find((membership) => membership.tenant.slug === slug.value)?.tenant
        .name ?? slug.value,
  )

  return { slug, name, session }
}
