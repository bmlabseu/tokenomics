/* Cost over time, stacked by model.
 *
 * Reads /cost-over-time, which buckets server-side in the tenant's timezone.
 * An earlier version reconstructed this from the FOCUS page because no
 * time-series endpoint existed; that could only ever cover one page of charges,
 * which is why `truncated` exists. */

import type { CostOverTimeResponse } from '@/api/types'
import { micros, type Micros } from './format'

export interface CostSeries {
  days: string[]
  models: string[]
  /** Parallel to `days`, one array per model, in micros. */
  byModel: Record<string, Micros[]>
  total: Micros
  /** Retained for the chart's footnote; the endpoint never truncates. */
  truncated: boolean
}

const EMPTY: CostSeries = {
  days: [],
  models: [],
  byModel: {},
  total: micros(0),
  truncated: false,
}

export function buildCostSeries(response: CostOverTimeResponse | undefined): CostSeries {
  if (!response || response.buckets.length === 0) return EMPTY

  const days = response.buckets.map((bucket) => bucket.bucket_start)
  const models = response.series

  // Every series gets a value at every bucket. A sparse array would make the
  // stack silently shift a model's slice onto the wrong day.
  const byModel: Record<string, Micros[]> = {}
  for (const model of models) {
    byModel[model] = response.buckets.map((bucket) => micros(bucket.values[model] ?? 0))
  }

  let total = 0
  for (const bucket of response.buckets) {
    for (const value of Object.values(bucket.values)) total += value
  }

  return { days, models, byModel, total: micros(total), truncated: false }
}
