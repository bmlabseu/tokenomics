import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { Installation, InstallationListResponse } from '@/api/types'

function installation(overrides: Partial<Installation> = {}): Installation {
  return {
    id: 1,
    provider: 'gitlab',
    external_id: '42',
    display_name: 'acme-platform',
    created_at: '2026-08-20T10:00:00Z',
    last_synced_at: null,
    last_error: '',
    repository_count: 3,
    ...overrides,
  }
}

const listData = ref<InstallationListResponse | undefined>(undefined)
const listStatus = ref<'pending' | 'error' | 'success'>('success')
const createMutate = vi.fn()
const deleteMutate = vi.fn()
const rotateMutate = vi.fn()
const startMutate = vi.fn()

vi.mock('@/api/queries', () => ({
  useInstallations: () => ({ data: listData, status: listStatus, error: ref(null) }),
  useCreateInstallation: () => ({ mutate: createMutate, isPending: ref(false) }),
  useDeleteInstallation: () => ({ mutate: deleteMutate, isPending: ref(false) }),
  useRotateWebhookSecret: () => ({ mutate: rotateMutate, isPending: ref(false) }),
  useInstallStart: () => ({ mutate: startMutate, isPending: ref(false) }),
}))

import InstallationsPanel from './InstallationsPanel.vue'

function render() {
  return mount(InstallationsPanel, { props: { slug: 'acme' } })
}

describe('InstallationsPanel', () => {
  it('renders one row per installation', () => {
    listData.value = { installations: [installation()] }
    listStatus.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('acme-platform')
    expect(wrapper.text()).toContain('GitLab')
    expect(wrapper.text()).toContain('3')
  })

  it('renders an empty state with nothing connected yet', () => {
    listData.value = { installations: [] }
    listStatus.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('No code host connected yet')
    expect(wrapper.find('table').exists()).toBe(false)
  })

  it('shows a last_error inline on the row it belongs to', () => {
    listData.value = {
      installations: [installation({ last_error: 'Bitbucket rejected these credentials.' })],
    }
    listStatus.value = 'success'

    const wrapper = render()

    expect(wrapper.text()).toContain('Bitbucket rejected these credentials.')
  })

  it('opens the provider URL when Connect GitHub resolves', () => {
    listData.value = { installations: [] }
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
    startMutate.mockImplementation((_provider, opts) => {
      opts.onSuccess({ url: 'https://github.com/apps/tokenomics/installations/new?state=abc' })
    })

    const wrapper = render()
    wrapper
      .findAll('button')
      .find((b) => b.text() === 'Connect GitHub')!
      .trigger('click')

    expect(startMutate).toHaveBeenCalledWith('github', expect.anything())
    expect(openSpy).toHaveBeenCalledWith(
      'https://github.com/apps/tokenomics/installations/new?state=abc',
      '_blank',
      'noopener',
    )
    openSpy.mockRestore()
  })

  it('shows the secret once after a mocked Bitbucket create', async () => {
    listData.value = { installations: [] }
    createMutate.mockImplementation((_body, opts) => {
      opts.onSuccess({
        installation: installation({ provider: 'bitbucket' }),
        webhook_secret: 'shh-secret',
        webhook_url: 'https://tokenomics.example/api/v1/webhooks/bitbucket',
      })
    })

    const wrapper = render()
    await wrapper.find('#bb-workspace').setValue('acme')
    await wrapper.find('#bb-username').setValue('victor')
    await wrapper.find('#bb-app-password').setValue('app-pass')
    await wrapper.find('form').trigger('submit')

    expect(createMutate).toHaveBeenCalledWith(
      { provider: 'bitbucket', external_id: 'acme', credentials: 'victor:app-pass' },
      expect.anything(),
    )
    expect(wrapper.text()).toContain('shh-secret')
    expect(wrapper.text()).toContain('shown once')
  })

  it('hides Rotate secret for GitHub, whose webhook secret is app-global', () => {
    listData.value = { installations: [installation({ provider: 'github' })] }

    const wrapper = render()

    expect(wrapper.findAll('button').some((b) => b.text() === 'Rotate secret')).toBe(false)
  })

  it('requires a second click before removing an installation', async () => {
    listData.value = { installations: [installation()] }

    const wrapper = render()
    const removeButton = wrapper.findAll('button').find((b) => b.text() === 'Remove')!
    await removeButton.trigger('click')

    expect(deleteMutate).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Confirm remove?')

    const confirmButton = wrapper.findAll('button').find((b) => b.text() === 'Confirm remove?')!
    await confirmButton.trigger('click')

    expect(deleteMutate).toHaveBeenCalledWith(1)
  })
})
