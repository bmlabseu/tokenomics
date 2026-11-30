/* The URL is the state container.
 *
 * Date range, filters, sort and page live in the query string, because the
 * thing people do with a number in this product is paste the page into Slack
 * and argue about it. State held in a ref does not survive that. */

import { computed, type WritableComputedRef } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { daysAgo, toIsoDay } from './format'

/** A query parameter as a writable ref. Writing the default removes the key,
 *  so a shared URL carries only what the sharer actually changed. */
export function useQueryParam(key: string, fallback: string): WritableComputedRef<string> {
  const route = useRoute()
  const router = useRouter()

  return computed({
    get: () => {
      const raw = route.query[key]
      const value = Array.isArray(raw) ? raw[0] : raw
      return typeof value === 'string' && value !== '' ? value : fallback
    },
    set: (value: string) => {
      const query = { ...route.query }
      if (value === fallback || value === '') delete query[key]
      else query[key] = value
      // `replace`, not `push`: dragging a date range should not fill the back
      // button with every intermediate state.
      void router.replace({ query })
    },
  })
}

export function useNumberParam(key: string, fallback: number): WritableComputedRef<number> {
  const raw = useQueryParam(key, String(fallback))
  return computed({
    get: () => {
      const parsed = Number(raw.value)
      return Number.isFinite(parsed) ? parsed : fallback
    },
    set: (value: number) => {
      raw.value = String(value)
    },
  })
}

export interface DateRange {
  start: string
  end: string
}

export const DEFAULT_RANGE_DAYS = 30

export interface RangePreset {
  id: string
  label: string
  days: number
}

export const RANGE_PRESETS: readonly RangePreset[] = [
  { id: '7d', label: '7 days', days: 7 },
  { id: '30d', label: '30 days', days: 30 },
  { id: '90d', label: '90 days', days: 90 },
  { id: '365d', label: '12 months', days: 365 },
] as const

/** Absolute dates in the URL, never a relative token: 'last 30 days' means a
 *  different window tomorrow, and a screenshot of one is unreproducible. */
export function useDateRange() {
  const today = toIsoDay(new Date())
  const start = useQueryParam('start', daysAgo(DEFAULT_RANGE_DAYS))
  const end = useQueryParam('end', today)

  function setPreset(days: number) {
    start.value = daysAgo(days)
    end.value = today
  }

  const activePreset = computed(
    () =>
      RANGE_PRESETS.find((preset) => start.value === daysAgo(preset.days) && end.value === today)
        ?.id ?? null,
  )

  return { start, end, setPreset, activePreset }
}

export type SortDirection = 'asc' | 'desc'

export function useSort(defaultKey: string, defaultDirection: SortDirection = 'desc') {
  const sort = useQueryParam('sort', `${defaultKey}:${defaultDirection}`)

  const key = computed(() => sort.value.split(':')[0] ?? defaultKey)
  const direction = computed<SortDirection>(() => (sort.value.endsWith(':asc') ? 'asc' : 'desc'))

  function toggle(nextKey: string) {
    // First click on a new column sorts descending: on a spend table the
    // interesting end is always the top.
    const next: SortDirection =
      key.value === nextKey && direction.value === 'desc' ? 'asc' : 'desc'
    sort.value = `${nextKey}:${next}`
  }

  return { key, direction, toggle }
}

export function compareBy<T>(
  rows: readonly T[],
  read: (row: T) => number | string | null,
  direction: SortDirection,
): T[] {
  const sign = direction === 'asc' ? 1 : -1
  return [...rows].sort((left, right) => {
    const a = read(left)
    const b = read(right)
    // Nulls sink regardless of direction: an unmeasured row is not the
    // cheapest row.
    if (a === null) return 1
    if (b === null) return -1
    if (typeof a === 'string' || typeof b === 'string') {
      return sign * String(a).localeCompare(String(b))
    }
    return sign * (a - b)
  })
}
