import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type {
  MfaStatus,
  TotpProvisioning,
  UserSessionListResponse,
  UserSessionRow,
} from '@/api/types'

function sessionRow(overrides: Partial<UserSessionRow> = {}): UserSessionRow {
  return {
    id: 1,
    created_at: '2026-08-20T10:00:00Z',
    last_seen_at: '2026-08-21T10:00:00Z',
    user_agent: 'Mozilla/5.0',
    ip_address: '10.0.0.1',
    current: false,
    ...overrides,
  }
}

const mfaData = ref<MfaStatus | undefined>(undefined)
const mfaStatus = ref<'pending' | 'error' | 'success'>('success')
const sessionsData = ref<UserSessionListResponse | undefined>(undefined)
const sessionsStatus = ref<'pending' | 'error' | 'success'>('success')

const activateMutate = vi.fn()
const deactivateMutate = vi.fn()
const changePasswordMutate = vi.fn()
const revokeMutate = vi.fn()

vi.mock('@/api/queries', () => ({
  useMfaStatus: () => ({ data: mfaData, status: mfaStatus, error: ref(null) }),
  useActivateTotp: () => ({ mutate: activateMutate, isPending: ref(false) }),
  useDeactivateTotp: () => ({ mutate: deactivateMutate, isPending: ref(false) }),
  useChangePassword: () => ({ mutate: changePasswordMutate, isPending: ref(false) }),
  useSessions: () => ({ data: sessionsData, status: sessionsStatus, error: ref(null) }),
  useRevokeSession: () => ({ mutate: revokeMutate, isPending: ref(false) }),
}))

import SecurityPanel from './SecurityPanel.vue'

function render() {
  return mount(SecurityPanel)
}

describe('SecurityPanel', () => {
  it('renders a not-enrolled message and a setup button when TOTP is off', () => {
    mfaData.value = { totp_enabled: false }
    sessionsData.value = { sessions: [] }

    const wrapper = render()

    expect(wrapper.text()).toContain('No second factor is enrolled')
    expect(wrapper.text()).toContain('Set up two-factor authentication')
  })

  it('renders an enrolled message and a turn-off button when TOTP is on', () => {
    mfaData.value = { totp_enabled: true }
    sessionsData.value = { sessions: [] }

    const wrapper = render()

    expect(wrapper.text()).toContain('An authenticator app is protecting sign-in')
    expect(wrapper.text()).toContain('Turn off two-factor authentication')
  })

  it('starts enrolment and shows the provisioning secret', async () => {
    mfaData.value = { totp_enabled: false }
    sessionsData.value = { sessions: [] }
    activateMutate.mockImplementation((_arg, options) => {
      const result: TotpProvisioning = {
        enabled: false,
        secret: 'ABCDEF123456',
        otpauth_url:
          'otpauth://totp/Tokenomics:ada@acme.example?secret=ABCDEF123456&issuer=Tokenomics',
      }
      options?.onSuccess?.(result)
    })

    const wrapper = render()
    const setupButton = wrapper
      .findAll('button')
      .find((b) => b.text() === 'Set up two-factor authentication')
    await setupButton?.trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.text()).toContain('ABCDEF123456')
    expect(wrapper.text()).toContain('otpauth://totp/')
  })

  it('renders one row per active session, marking the current one', () => {
    mfaData.value = { totp_enabled: false }
    sessionsData.value = { sessions: [sessionRow({ current: true }), sessionRow({ id: 2 })] }

    const wrapper = render()

    expect(wrapper.text()).toContain('this device')
    expect(wrapper.text()).toContain('Sign out')
    expect(wrapper.text()).toContain('Revoke')
  })

  it('revokes a session when its button is clicked', async () => {
    mfaData.value = { totp_enabled: false }
    sessionsData.value = { sessions: [sessionRow({ id: 7 })] }

    const wrapper = render()
    const revokeButton = wrapper.findAll('button').find((b) => b.text() === 'Revoke')
    await revokeButton?.trigger('click')

    expect(revokeMutate).toHaveBeenCalledWith(7)
  })

  it('submits a password change', async () => {
    mfaData.value = { totp_enabled: false }
    sessionsData.value = { sessions: [] }
    changePasswordMutate.mockImplementation((_body, options) => {
      options?.onSuccess?.()
    })

    const wrapper = render()
    await wrapper.find('#current-password').setValue('old-pass')
    await wrapper.find('#new-password').setValue('new-strong-pass')
    await wrapper.find('form').trigger('submit')

    expect(changePasswordMutate).toHaveBeenCalledWith(
      { current_password: 'old-pass', new_password: 'new-strong-pass' },
      expect.anything(),
    )
    await wrapper.vm.$nextTick()
    expect(wrapper.text()).toContain('Every other session on this account has been signed out')
  })
})
