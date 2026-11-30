/* The mutations are mocked, not the endpoints: this is about the form wiring
 * -- which field maps to which credential key, that a probe's hint renders,
 * that Connect calls the create mutation -- not about the HTTP layer, which
 * `queries.spec` equivalents elsewhere do not exist for either (see
 * OnboardingView.spec.ts for the one place that pattern is used, for a
 * different reason: the plaintext-key cache behaviour). */
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { ConnectorListResponse, ConnectorProbeResponse, Role } from '@/api/types'

const connectorsData = ref<ConnectorListResponse | null>(null)
const createMutate = vi.fn()
const probeMutate = vi.fn()
const deleteMutate = vi.fn()
const role = ref<Role | null>('owner')

vi.mock('@/api/queries', () => ({
  useConnectors: () => ({ data: connectorsData, status: ref('success'), error: ref(null) }),
  useCreateConnector: () => ({ mutate: createMutate }),
  useDeleteConnector: () => ({ mutate: deleteMutate }),
  useProbeConnector: () => ({ mutate: probeMutate }),
}))
vi.mock('@/lib/useTenant', () => ({
  useTenant: () => ({
    slug: ref('acme'),
    name: ref('Acme'),
    session: {
      get role() {
        return role.value
      },
    },
  }),
}))

import ConnectorsView from './ConnectorsView.vue'

const render = () => mount(ConnectorsView, { global: { stubs: { PageHeader: true } } })

/** The DeepSeek row is used throughout: one credential field (`creds.api_key`),
 *  so a submission's payload is unambiguous to assert on. */
function withDeepSeekAvailable() {
  connectorsData.value = {
    available: [{ key: 'deepseek', display_name: 'DeepSeek', kind: 'usage', capabilities: [] }],
    connections: [],
  }
}

describe('ConnectorsView', () => {
  beforeEach(() => {
    createMutate.mockReset()
    probeMutate.mockReset()
    deleteMutate.mockReset()
    role.value = 'owner'
    withDeepSeekAvailable()
  })

  it('renders every available provider', () => {
    expect(render().text()).toContain('DeepSeek')
  })

  it('shows the connected state instead of a form once a connection exists', () => {
    connectorsData.value = {
      available: [{ key: 'deepseek', display_name: 'DeepSeek', kind: 'usage', capabilities: [] }],
      connections: [
        {
          provider: 'deepseek',
          config: {},
          enabled: true,
          synced_at: '2026-08-20T10:00:00Z',
          last_error: '',
          last_error_at: null,
        },
      ],
    }
    const wrapper = render()

    expect(wrapper.text()).toContain('Connected')
    expect(wrapper.find('input').exists()).toBe(false)
  })

  it('submitting the form calls the create mutation with the typed credential', async () => {
    const wrapper = render()

    await wrapper.find('input[type=password]').setValue('sk-test-key')
    await wrapper.find('form').trigger('submit')

    expect(createMutate).toHaveBeenCalledTimes(1)
    const [payload] = createMutate.mock.calls[0]!
    expect(payload).toEqual({
      provider: 'deepseek',
      creds: { api_key: 'sk-test-key' },
      config: {},
    })
  })

  it('shows the hint a probe returns', async () => {
    probeMutate.mockImplementation(
      (_vars: unknown, handlers: { onSuccess?: (r: ConnectorProbeResponse) => void }) => {
        handlers.onSuccess?.({
          ok: false,
          hint: 'That looks like an API key, not an admin key.',
          detail: {},
        })
      },
    )
    const wrapper = render()

    const testButton = wrapper.findAll('button').find((btn) => btn.text() === 'Test')
    if (!testButton) throw new Error('no "Test" button found')
    await testButton.trigger('click')

    expect(wrapper.text()).toContain('That looks like an API key, not an admin key.')
  })

  it('hides the connect form and the remove button from a plain member', () => {
    role.value = 'member'
    const wrapper = render()

    expect(wrapper.find('form').exists()).toBe(false)
    expect(wrapper.findAll('button').some((btn) => btn.text() === 'Remove')).toBe(false)
  })
})
