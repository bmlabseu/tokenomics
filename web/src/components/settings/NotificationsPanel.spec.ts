import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type {
  BudgetRule,
  BudgetRuleListResponse,
  NotificationLogPage,
  NotificationTarget,
  NotificationTargetListResponse,
} from '@/api/types'

function target(overrides: Partial<NotificationTarget> = {}): NotificationTarget {
  return {
    id: 1,
    kind: 'email',
    address: 'oncall@acme.example',
    has_secret: false,
    created_at: '2026-08-20T10:00:00Z',
    revoked_at: null,
    ...overrides,
  }
}

function rule(overrides: Partial<BudgetRule> = {}): BudgetRule {
  return {
    id: 1,
    scope_kind: 'org',
    scope_key: '',
    window: 'month',
    threshold_usd_micros: 50_000_000,
    target: 1,
    enabled: true,
    last_fired_at: null,
    created_at: '2026-08-20T10:00:00Z',
    ...overrides,
  }
}

const targetsData = ref<NotificationTargetListResponse | undefined>(undefined)
const targetsStatus = ref<'pending' | 'error' | 'success'>('success')
const budgetsData = ref<BudgetRuleListResponse | undefined>(undefined)
const budgetsStatus = ref<'pending' | 'error' | 'success'>('success')
const logData = ref<NotificationLogPage | undefined>(undefined)
const logStatus = ref<'pending' | 'error' | 'success'>('success')

const createTargetMutate = vi.fn()
const deleteTargetMutate = vi.fn()
const createRuleMutate = vi.fn()
const updateRuleMutate = vi.fn()
const deleteRuleMutate = vi.fn()
const testRuleMutate = vi.fn()

vi.mock('@/api/queries', () => ({
  useNotificationTargets: () => ({ data: targetsData, status: targetsStatus, error: ref(null) }),
  useCreateNotificationTarget: () => ({ mutate: createTargetMutate, isPending: ref(false) }),
  useDeleteNotificationTarget: () => ({ mutate: deleteTargetMutate, isPending: ref(false) }),
  useBudgetRules: () => ({ data: budgetsData, status: budgetsStatus, error: ref(null) }),
  useCreateBudgetRule: () => ({ mutate: createRuleMutate, isPending: ref(false) }),
  useUpdateBudgetRule: () => ({ mutate: updateRuleMutate, isPending: ref(false) }),
  useDeleteBudgetRule: () => ({ mutate: deleteRuleMutate, isPending: ref(false) }),
  useTestBudgetRule: () => ({ mutate: testRuleMutate, isPending: ref(false) }),
  useNotificationLog: () => ({ data: logData, status: logStatus, error: ref(null) }),
}))

import NotificationsPanel from './NotificationsPanel.vue'

function render() {
  return mount(NotificationsPanel, { props: { slug: 'acme' } })
}

describe('NotificationsPanel', () => {
  it('renders one row per notification target', () => {
    targetsData.value = { targets: [target()] }
    budgetsData.value = { rules: [] }
    logData.value = { events: [], next_before: null }

    const wrapper = render()

    expect(wrapper.text()).toContain('oncall@acme.example')
  })

  it('renders an empty state with no targets configured', () => {
    targetsData.value = { targets: [] }
    budgetsData.value = { rules: [] }
    logData.value = { events: [], next_before: null }

    const wrapper = render()

    expect(wrapper.text()).toContain('No notification targets yet')
  })

  it('renders a budget rule with its scope and threshold', () => {
    targetsData.value = { targets: [target()] }
    budgetsData.value = { rules: [rule({ scope_kind: 'team', scope_key: 'platform' })] }
    logData.value = { events: [], next_before: null }

    const wrapper = render()

    expect(wrapper.text()).toContain('team: platform')
    expect(wrapper.text()).toContain('$50.00')
  })

  it('sends a test alert when the test button is clicked', async () => {
    targetsData.value = { targets: [target()] }
    budgetsData.value = { rules: [rule()] }
    logData.value = { events: [], next_before: null }

    const wrapper = render()
    const testButton = wrapper.findAll('button').find((b) => b.text() === 'Test')
    await testButton?.trigger('click')

    expect(testRuleMutate).toHaveBeenCalledWith(1, expect.anything())
  })

  it('renders the delivery log with success and failure outcomes', () => {
    targetsData.value = { targets: [] }
    budgetsData.value = { rules: [] }
    logData.value = {
      events: [
        {
          id: 1,
          kind: 'digest',
          target_label: 'email:oncall@acme.example',
          sent_at: '2026-08-20T10:00:00Z',
          success: true,
          error: '',
          payload_digest: 'x'.repeat(64),
        },
        {
          id: 2,
          kind: 'budget_alert',
          target_label: 'webhook:https://hooks.example/x',
          sent_at: '2026-08-20T09:00:00Z',
          success: false,
          error: 'timed out',
          payload_digest: 'y'.repeat(64),
        },
      ],
      next_before: null,
    }

    const wrapper = render()

    expect(wrapper.text()).toContain('sent')
    expect(wrapper.text()).toContain('failed: timed out')
  })
})
