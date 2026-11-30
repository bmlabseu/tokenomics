/* A raw ingest key lives in exactly one HTTP response -- the one that issued
 * it. Rotating must show that response's value without a refetch, because a
 * refetch of `setup` would only ever see the placeholder (the plaintext is
 * never stored). This exercises the real `useRotateKey`/`useSetup` query
 * bindings, not a mock of them, so a regression back to
 * `invalidateQueries` -- which would make the freshly issued key vanish
 * behind the placeholder -- fails this test. */
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { SetupResponse } from '@/api/types'

const apiGet = vi.fn()
const apiPost = vi.fn()

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      get: (...args: unknown[]) => apiGet(...args),
      post: (...args: unknown[]) => apiPost(...args),
      patch: vi.fn(),
    },
  }
})

vi.mock('@/lib/useTenant', () => ({
  // A plain member: the "Connect your code host" panel is IsTenantAdmin-gated
  // and this spec is about the ingest key, not that panel -- see
  // `InstallationsPanel.spec.ts` for its own coverage.
  useTenant: () => ({ slug: ref('acme'), name: ref('Acme'), session: { role: 'member' } }),
}))

// OnboardingView only needs `agentKey`; a plain ref stands in for the
// router-backed query param without mounting a router.
vi.mock('@/lib/urlState', () => ({
  useQueryParam: () => ref(''),
}))

// The "Connect your code host" panel's button navigates via `useRouter()`;
// this spec never clicks it, so a bare stub is enough to satisfy the
// injection without mounting a real router.
vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
}))

import OnboardingView from './OnboardingView.vue'

const baseSetup: SetupResponse = {
  tenant: { slug: 'acme', name: 'Acme' },
  endpoint: 'https://tokenomics.acme.example',
  ingest_key: {
    value: 'REPLACE_WITH_TENANT_INGEST_KEY',
    available: false,
    label: 'onboarding:dev@acme.example',
  },
  agents: [],
}

async function render() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  const wrapper = mount(OnboardingView, {
    global: {
      plugins: [[VueQueryPlugin, { queryClient }]],
      stubs: { PageHeader: true },
    },
  })
  await flushAll()
  return wrapper
}

async function flushAll() {
  // Query callbacks resolve over a couple of microtask/timer turns; two
  // ticks is enough for both the fetch and the re-render.
  await Promise.resolve()
  await Promise.resolve()
}

describe('OnboardingView', () => {
  beforeEach(() => {
    apiGet.mockReset()
    apiPost.mockReset()
  })

  it('shows the placeholder, not a key, once one already exists', async () => {
    apiGet.mockResolvedValue(baseSetup)
    const wrapper = await render()

    expect(wrapper.findAll('code.value')[1]!.text()).toBe('REPLACE_WITH_TENANT_INGEST_KEY')
    expect(wrapper.text()).toContain('Generate key')
  })

  it('shows the freshly issued key after rotating, without refetching setup', async () => {
    apiGet.mockResolvedValue(baseSetup)
    const wrapper = await render()

    apiPost.mockResolvedValue({
      value: 'al_fresh0000000000000000000000000',
      available: true,
      label: 'onboarding:dev@acme.example',
    })
    const rotateButton = wrapper.findAll('button').find((btn) => btn.text() === 'Generate key')
    if (!rotateButton) throw new Error('no "Generate key" button found')
    await rotateButton.trigger('click')
    await flushAll()

    expect(wrapper.findAll('code.value')[1]!.text()).toBe('al_fresh0000000000000000000000000')
    expect(wrapper.text()).toContain('Rotate key')
    // One GET for the initial load, and no second GET triggered by the
    // rotation -- the new value came from the POST response, not a refetch.
    expect(apiGet).toHaveBeenCalledTimes(1)
    expect(apiPost).toHaveBeenCalledTimes(1)
  })
})
