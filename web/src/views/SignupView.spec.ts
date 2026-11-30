/* Self-serve signup: submits the shape-dependent fields `SignupSerializer`
 * expects, and turns a 409 into a "sign in instead" message rather than a
 * bare error, since that is the one status code this endpoint uses to mean
 * something other than "something went wrong". */
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import type { SignupResponse } from '@/api/types'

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

const routerReplace = vi.fn()
vi.mock('vue-router', () => ({
  useRouter: () => ({ replace: routerReplace }),
}))

import SignupView from './SignupView.vue'

function render() {
  return mount(SignupView, { global: { stubs: { RouterLink: { template: '<a><slot /></a>' } } } })
}

async function flushAll() {
  await Promise.resolve()
  await Promise.resolve()
}

describe('SignupView', () => {
  beforeEach(() => {
    apiPost.mockReset()
    sessionLoad.mockReset()
    routerReplace.mockReset()
  })

  it('submits a solo signup, loads the session, and lands on overview', async () => {
    const response: SignupResponse = {
      email: 'me@acme.example',
      display_name: 'me',
      tenant: 'me',
    }
    apiPost.mockResolvedValue(response)
    const wrapper = render()

    await wrapper.find('#email').setValue('me@acme.example')
    await wrapper.find('#password').setValue('correct-horse-battery')
    await wrapper.find('form').trigger('submit')
    await flushAll()

    expect(apiPost).toHaveBeenCalledWith('/auth/signup', {
      email: 'me@acme.example',
      password: 'correct-horse-battery',
      shape: 'solo',
      organisation_name: undefined,
    })
    expect(sessionLoad).toHaveBeenCalledOnce()
    expect(routerReplace).toHaveBeenCalledWith({ name: 'overview' })
  })

  it('requires and sends an organisation name when that shape is chosen', async () => {
    apiPost.mockResolvedValue({ email: 'me@acme.example', display_name: '', tenant: 'acme' })
    const wrapper = render()

    await wrapper.find('#email').setValue('me@acme.example')
    await wrapper.find('#password').setValue('correct-horse-battery')
    await wrapper.find('input[value="organisation"]').setValue(true)

    // No organisation name yet -- the submit button stays disabled rather
    // than sending a request the backend would 400 on.
    expect(wrapper.find('button[type="submit"]').attributes('disabled')).toBeDefined()

    await wrapper.find('#organisation-name').setValue('Acme, Inc.')
    await wrapper.find('form').trigger('submit')
    await flushAll()

    expect(apiPost).toHaveBeenCalledWith('/auth/signup', {
      email: 'me@acme.example',
      password: 'correct-horse-battery',
      shape: 'organisation',
      organisation_name: 'Acme, Inc.',
    })
  })

  it('renders a 409 as "already has an account -- sign in"', async () => {
    apiPost.mockRejectedValue(
      new ApiError(409, { detail: 'An account with that email already exists.' }, '/auth/signup'),
    )
    const wrapper = render()

    await wrapper.find('#email').setValue('me@acme.example')
    await wrapper.find('#password').setValue('correct-horse-battery')
    await wrapper.find('form').trigger('submit')
    await flushAll()

    expect(wrapper.text()).toContain('already exists')
    expect(wrapper.text()).toContain('sign in')
    expect(routerReplace).not.toHaveBeenCalled()
  })
})
