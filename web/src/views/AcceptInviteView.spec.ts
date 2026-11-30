/* Redeeming an invitation is one POST on mount; the router guard is what
 * already guaranteed a session exists by the time this component renders, so
 * the only thing left to test here is what happens to the token from the
 * query string and to whatever the endpoint answers with. */
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import { ApiError } from '@/api/client'
import type { AcceptInvitationResponse } from '@/api/types'

const apiPost = vi.fn()
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: { ...actual.api, post: (...args: unknown[]) => apiPost(...args) },
  }
})

const sessionLoad = vi.fn()
vi.mock('@/stores/session', () => ({
  useSessionStore: () => ({ load: sessionLoad }),
}))

const routeQuery = ref<Record<string, string>>({ token: 'a-token' })
const routerReplace = vi.fn()
vi.mock('vue-router', () => ({
  useRoute: () => ({ query: routeQuery.value }),
  useRouter: () => ({ replace: routerReplace }),
}))

import AcceptInviteView from './AcceptInviteView.vue'

function render() {
  return mount(AcceptInviteView, {
    global: { stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
}

async function flushAll() {
  await Promise.resolve()
  await Promise.resolve()
}

describe('AcceptInviteView', () => {
  beforeEach(() => {
    apiPost.mockReset()
    sessionLoad.mockReset()
    routerReplace.mockReset()
    routeQuery.value = { token: 'a-token' }
  })

  it('posts the token from the query string', async () => {
    const response: AcceptInvitationResponse = {
      tenant: { slug: 'acme', name: 'Acme' },
      role: 'member',
    }
    apiPost.mockResolvedValue(response)
    render()
    await flushAll()

    expect(apiPost).toHaveBeenCalledWith('/invitations/accept', { token: 'a-token' })
  })

  it('loads the session and redirects to overview with the joined org, on success', async () => {
    apiPost.mockResolvedValue({ tenant: { slug: 'acme', name: 'Acme' }, role: 'member' })
    render()
    await flushAll()

    expect(sessionLoad).toHaveBeenCalledOnce()
    expect(routerReplace).toHaveBeenCalledWith({
      name: 'overview',
      query: { org: 'acme' },
    })
  })

  it('renders the backend detail for an invalid token, without redirecting', async () => {
    apiPost.mockRejectedValue(
      new ApiError(400, { detail: 'invitation was revoked' }, '/invitations/accept'),
    )
    const wrapper = render()
    await flushAll()

    expect(wrapper.text()).toContain('invitation was revoked')
    expect(routerReplace).not.toHaveBeenCalled()
    expect(sessionLoad).not.toHaveBeenCalled()
  })

  it('renders a clear message when the link has no token at all', async () => {
    routeQuery.value = {}
    const wrapper = render()
    await flushAll()

    expect(apiPost).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('missing its token')
  })
})
