import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { VendorPlan, VendorPlanListResponse } from '@/api/types'

function plan(overrides: Partial<VendorPlan> = {}): VendorPlan {
  return {
    id: 1,
    provider: 'anthropic',
    label: '40x Claude Max',
    seats: 40,
    monthly_price_micros: 90_000_000,
    reset_day: 15,
    created_at: '2026-08-20T10:00:00Z',
    ...overrides,
  }
}

const plansData = ref<VendorPlanListResponse | undefined>(undefined)
const plansStatus = ref<'pending' | 'error' | 'success'>('success')

const createMutate = vi.fn()
const updateMutate = vi.fn()
const deleteMutate = vi.fn()

vi.mock('@/api/queries', () => ({
  useVendorPlans: () => ({ data: plansData, status: plansStatus, error: ref(null) }),
  useCreateVendorPlan: () => ({ mutate: createMutate, isPending: ref(false) }),
  useUpdateVendorPlan: () => ({ mutate: updateMutate, isPending: ref(false) }),
  useDeleteVendorPlan: () => ({ mutate: deleteMutate, isPending: ref(false) }),
}))

import VendorPlansPanel from './VendorPlansPanel.vue'

function render() {
  return mount(VendorPlansPanel, { props: { slug: 'acme' } })
}

describe('VendorPlansPanel', () => {
  beforeEach(() => {
    createMutate.mockClear()
    updateMutate.mockClear()
    deleteMutate.mockClear()
  })

  it('renders one row per vendor plan', () => {
    plansData.value = { plans: [plan()] }

    const wrapper = render()

    expect(wrapper.text()).toContain('40x Claude Max')
    expect(wrapper.text()).toContain('$90.00')
  })

  it('renders an empty state with no plans configured', () => {
    plansData.value = { plans: [] }

    const wrapper = render()

    expect(wrapper.text()).toContain('No vendor plans yet')
  })

  it('submits a new plan with the price converted to micros', async () => {
    plansData.value = { plans: [] }

    const wrapper = render()
    await wrapper.find('#plan-provider').setValue('anthropic')
    await wrapper.find('#plan-label').setValue('Eng team Max')
    await wrapper.find('#plan-seats').setValue('10')
    await wrapper.find('#plan-price').setValue('90')
    await wrapper.find('#plan-reset-day').setValue('15')
    await wrapper.find('form').trigger('submit')

    expect(createMutate).toHaveBeenCalledWith(
      {
        provider: 'anthropic',
        label: 'Eng team Max',
        seats: 10,
        monthly_price_micros: 90_000_000,
        reset_day: 15,
      },
      expect.anything(),
    )
  })

  it('rejects a reset day outside 1-28 before ever calling the API', async () => {
    plansData.value = { plans: [] }

    const wrapper = render()
    await wrapper.find('#plan-provider').setValue('anthropic')
    await wrapper.find('#plan-label').setValue('Eng team Max')
    await wrapper.find('#plan-seats').setValue('10')
    await wrapper.find('#plan-price').setValue('90')
    await wrapper.find('#plan-reset-day').setValue('29')
    await wrapper.find('form').trigger('submit')

    expect(createMutate).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Reset day must be between 1 and 28.')
  })

  it('edits a plan in place and saves with the price converted to micros', async () => {
    plansData.value = { plans: [plan()] }

    const wrapper = render()
    const editButton = wrapper.findAll('button').find((b) => b.text() === 'Edit')
    await editButton?.trigger('click')

    const saveButton = wrapper.findAll('button').find((b) => b.text() === 'Save')
    await saveButton?.trigger('click')

    expect(updateMutate).toHaveBeenCalledWith(
      {
        id: 1,
        seats: 40,
        monthly_price_micros: 90_000_000,
        reset_day: 15,
      },
      expect.anything(),
    )
  })

  it('removes a plan when Remove is clicked', async () => {
    plansData.value = { plans: [plan()] }

    const wrapper = render()
    const removeButton = wrapper.findAll('button').find((b) => b.text() === 'Remove')
    await removeButton?.trigger('click')

    expect(deleteMutate).toHaveBeenCalledWith(1)
  })
})
