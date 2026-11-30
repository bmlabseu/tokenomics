/* The organisation picker: a switch only moves the page once the server has
 * accepted it, and a refused switch puts the picker back with a visible error
 * instead of naming an organisation the page is not showing. */
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const switchTenant = vi.fn()
vi.mock('@/stores/session', () => ({
  useSessionStore: () => ({
    memberships: [
      { tenant: { slug: 'demo', name: 'Acme' } },
      { tenant: { slug: 'local', name: 'Local' } },
    ],
    activeTenant: { slug: 'demo', name: 'Acme' },
    role: 'owner',
    me: { user: { email: 'owner@acme.example' } },
    switchTenant,
  }),
}))

vi.mock('@/stores/theme', () => ({
  useThemeStore: () => ({ choice: 'system', cycle: vi.fn() }),
}))

const routerReplace = vi.fn()
vi.mock('vue-router', () => ({
  useRoute: () => ({ name: 'overview', query: { org: 'demo' } }),
  useRouter: () => ({ replace: routerReplace, push: vi.fn() }),
  RouterLink: { template: '<a><slot /></a>' },
}))

import AppShell from './AppShell.vue'

describe('AppShell organisation picker', () => {
  beforeEach(() => {
    switchTenant.mockReset()
    routerReplace.mockReset()
  })

  it('switches the server-side tenant, then points the route at the new org', async () => {
    switchTenant.mockResolvedValue(undefined)
    const wrapper = mount(AppShell)

    await wrapper.find('select[aria-label="Organisation"]').setValue('local')
    await flushPromises()

    expect(switchTenant).toHaveBeenCalledWith('local')
    expect(routerReplace).toHaveBeenCalledWith({ query: { org: 'local' } })
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('puts the picker back and shows why when the switch is refused', async () => {
    switchTenant.mockRejectedValue(new Error('CSRF Failed: Origin checking failed'))
    const wrapper = mount(AppShell)
    const select = wrapper.find<HTMLSelectElement>('select[aria-label="Organisation"]')

    await select.setValue('local')
    await flushPromises()

    expect(routerReplace).not.toHaveBeenCalled()
    expect(select.element.value).toBe('demo')
    expect(wrapper.find('[role="alert"]').text()).toContain('CSRF Failed')
  })
})
