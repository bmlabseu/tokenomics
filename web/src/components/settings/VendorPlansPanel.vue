<script setup lang="ts">
/* Declared vendor subscription contracts: seats, price and the cycle reset day.
 *
 * Self-contained, like NotificationsPanel: it runs its own queries so
 * SettingsView just drops it into a panel. This is CRUD on the *contract*
 * (what the tenant told us they pay); the read-only cycle-usage view built
 * from it lives on SeatsView (PlanCycles.vue), open to any member. */
import { computed, ref } from 'vue'

import { ApiError } from '@/api/client'
import {
  useCreateVendorPlan,
  useDeleteVendorPlan,
  useUpdateVendorPlan,
  useVendorPlans,
} from '@/api/queries'
import type { VendorPlan } from '@/api/types'
import AppButton from '@/components/ui/AppButton.vue'
import StateBlock from '@/components/ui/StateBlock.vue'
import { formatTimestamp, formatUsd, micros, usdNumber } from '@/lib/format'

const props = defineProps<{ slug: string }>()
const slug = computed(() => props.slug)

const plansQuery = useVendorPlans(slug)
const createPlan = useCreateVendorPlan(slug)
const updatePlan = useUpdateVendorPlan(slug)
const deletePlan = useDeleteVendorPlan(slug)
const plans = computed(() => plansQuery.data.value?.plans ?? [])

const newProvider = ref('anthropic')
const newLabel = ref('')
const newSeats = ref('')
const newPrice = ref('')
const newResetDay = ref('1')
const formError = ref('')

function addPlan() {
  formError.value = ''
  const seats = Number(newSeats.value)
  const dollars = Number(newPrice.value)
  const resetDay = Number(newResetDay.value)

  if (!newLabel.value.trim()) {
    formError.value = 'Give the plan a label.'
    return
  }
  if (!Number.isInteger(seats) || seats < 1) {
    formError.value = 'Seats must be a positive whole number.'
    return
  }
  if (!Number.isFinite(dollars) || dollars < 0) {
    formError.value = 'Price must be zero or a positive amount.'
    return
  }
  if (!Number.isInteger(resetDay) || resetDay < 1 || resetDay > 28) {
    formError.value = 'Reset day must be between 1 and 28.'
    return
  }

  createPlan.mutate(
    {
      provider: newProvider.value.trim(),
      label: newLabel.value.trim(),
      seats,
      monthly_price_micros: micros(dollars * 1_000_000),
      reset_day: resetDay,
    },
    {
      onSuccess: () => {
        newLabel.value = ''
        newSeats.value = ''
        newPrice.value = ''
      },
      onError: (error) => {
        formError.value =
          error instanceof ApiError
            ? (error.body.detail ?? 'Could not create the plan.')
            : 'Could not create the plan.'
      },
    },
  )
}

const editingId = ref<number | null>(null)
const editSeats = ref('')
const editPrice = ref('')
const editResetDay = ref('')

function startEdit(plan: VendorPlan) {
  editingId.value = plan.id
  editSeats.value = String(plan.seats)
  editPrice.value = String(usdNumber(micros(plan.monthly_price_micros)))
  editResetDay.value = String(plan.reset_day)
}

function cancelEdit() {
  editingId.value = null
}

function saveEdit(plan: VendorPlan) {
  const seats = Number(editSeats.value)
  const dollars = Number(editPrice.value)
  const resetDay = Number(editResetDay.value)
  if (!Number.isInteger(seats) || seats < 1) return
  if (!Number.isFinite(dollars) || dollars < 0) return
  if (!Number.isInteger(resetDay) || resetDay < 1 || resetDay > 28) return

  updatePlan.mutate(
    {
      id: plan.id,
      seats,
      monthly_price_micros: micros(dollars * 1_000_000),
      reset_day: resetDay,
    },
    { onSuccess: () => (editingId.value = null) },
  )
}
</script>

<template>
  <div>
    <h3 class="section-title">Vendor plans</h3>
    <p class="text-sm text-muted">
      What you actually pay a vendor for a subscription -- seats, price per seat, and the day of
      the month the vendor's own billing cycle resets. Used to show each plan's cycle standing on
      the Seats page, not to price anything.
    </p>

    <form class="mt-3 flex flex-wrap items-end gap-3" @submit.prevent="addPlan">
      <div>
        <label class="label" for="plan-provider">Provider</label>
        <input
          id="plan-provider"
          v-model="newProvider"
          type="text"
          class="field"
          placeholder="anthropic"
          required
        />
      </div>
      <div>
        <label class="label" for="plan-label">Label</label>
        <input
          id="plan-label"
          v-model="newLabel"
          type="text"
          class="field"
          placeholder="40x Claude Max"
          required
        />
      </div>
      <div>
        <label class="label" for="plan-seats">Seats</label>
        <input id="plan-seats" v-model="newSeats" type="number" min="1" class="field" required />
      </div>
      <div>
        <label class="label" for="plan-price">Price / seat / month (USD)</label>
        <input
          id="plan-price"
          v-model="newPrice"
          type="number"
          min="0"
          step="0.01"
          class="field"
          required
        />
      </div>
      <div>
        <label class="label" for="plan-reset-day">Reset day</label>
        <input
          id="plan-reset-day"
          v-model="newResetDay"
          type="number"
          min="1"
          max="28"
          class="field"
          required
        />
      </div>
      <AppButton type="submit" :loading="createPlan.isPending.value">Add plan</AppButton>
    </form>
    <p v-if="formError" class="mt-2 text-sm text-critical" role="alert">{{ formError }}</p>

    <div class="mt-3">
      <StateBlock
        :status="plansQuery.status.value"
        :error="plansQuery.error.value"
        :empty="plans.length === 0"
        empty-title="No vendor plans yet"
        empty-detail="Add one above to track its billing cycle on the Seats page."
      >
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-muted">
              <th class="th">Provider</th>
              <th class="th">Label</th>
              <th class="th">Seats</th>
              <th class="th">Price / seat</th>
              <th class="th">Reset day</th>
              <th class="th">Added</th>
              <th class="th"></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="plan in plans" :key="plan.id" class="row">
              <template v-if="editingId === plan.id">
                <td class="td">{{ plan.provider }}</td>
                <td class="td">{{ plan.label }}</td>
                <td class="td">
                  <input v-model="editSeats" type="number" min="1" class="field field-sm" />
                </td>
                <td class="td">
                  <input
                    v-model="editPrice"
                    type="number"
                    min="0"
                    step="0.01"
                    class="field field-sm"
                  />
                </td>
                <td class="td">
                  <input
                    v-model="editResetDay"
                    type="number"
                    min="1"
                    max="28"
                    class="field field-sm"
                  />
                </td>
                <td class="td text-faint">{{ formatTimestamp(plan.created_at) }}</td>
                <td class="td">
                  <div class="flex justify-end gap-2">
                    <AppButton
                      variant="secondary"
                      size="sm"
                      :loading="updatePlan.isPending.value"
                      @click="saveEdit(plan)"
                    >
                      Save
                    </AppButton>
                    <AppButton variant="secondary" size="sm" @click="cancelEdit">
                      Cancel
                    </AppButton>
                  </div>
                </td>
              </template>
              <template v-else>
                <td class="td">{{ plan.provider }}</td>
                <td class="td text-strong">{{ plan.label }}</td>
                <td class="td">{{ plan.seats }}</td>
                <td class="td">{{ formatUsd(micros(plan.monthly_price_micros)) }}</td>
                <td class="td">{{ plan.reset_day }}</td>
                <td class="td text-faint">{{ formatTimestamp(plan.created_at) }}</td>
                <td class="td">
                  <div class="flex justify-end gap-2">
                    <AppButton variant="secondary" size="sm" @click="startEdit(plan)">
                      Edit
                    </AppButton>
                    <AppButton
                      variant="secondary"
                      size="sm"
                      :loading="deletePlan.isPending.value"
                      @click="deletePlan.mutate(plan.id)"
                    >
                      Remove
                    </AppButton>
                  </div>
                </td>
              </template>
            </tr>
          </tbody>
        </table>
      </StateBlock>
    </div>
  </div>
</template>

<style scoped>
.section-title {
  font-size: var(--fs-md);
  font-weight: 600;
}

.th {
  height: 26px;
  padding: 0 10px;
  font-weight: 500;
  border-bottom: 1px solid var(--line);
}

.row:hover {
  background: rgb(var(--surface-inset-rgb) / 0.7);
}

.td {
  padding: 8px 10px;
  border-bottom: 1px solid rgb(var(--line-rgb) / 0.6);
  vertical-align: top;
}

.label {
  display: block;
  margin-bottom: 4px;
  font-size: var(--fs-xs);
  color: var(--ink-muted);
}

.field {
  padding: 6px 10px;
  border-radius: var(--r-sm);
  background: var(--surface);
  box-shadow: inset 0 0 0 1px var(--line-strong);
  color: var(--ink);
  font-size: var(--fs-sm);
}

.field-sm {
  width: 90px;
}
</style>
