/* Reading the attribution envelope.
 *
 * The ladder has four rungs and the API reports cost against each. Everything
 * the UI claims about confidence is derived here, once, so a chip and the
 * number beside it can never disagree. */

import type { AttributionRung, Metric } from '@/api/types'
import { micros, type Micros } from './format'

/** Strongest first. The index is also the bar count `AttributionChip` fills. */
export const RUNGS: readonly AttributionRung[] = [
  'exact',
  'inferred_strong',
  'inferred_weak',
  'unattributed',
] as const

export const RUNG_BARS: Record<AttributionRung, number> = {
  exact: 3,
  inferred_strong: 2,
  inferred_weak: 1,
  unattributed: 0,
}

export const RUNG_LABEL: Record<AttributionRung, string> = {
  exact: 'Exact',
  inferred_strong: 'Inferred from branch',
  inferred_weak: 'Inferred from overlap',
  unattributed: 'Unattributed',
}

export const RUNG_DETAIL: Record<AttributionRung, string> = {
  exact: 'A commit on this pull request was recorded during the session.',
  inferred_strong: 'The session was on this branch, and the branch has exactly one open PR.',
  inferred_weak: 'The session overlapped this PR in time on the same repository.',
  unattributed: 'Measured spend that no link places on a pull request.',
}

export interface AttributionReading {
  /** The rung holding the largest share of the cost. */
  rung: AttributionRung
  /** Micros per rung, always all four keys. */
  breakdown: Record<AttributionRung, Micros>
  total: Micros
  /** Any cost below `exact`. Drives the dotted underline on the number itself,
   *  deliberately more conservative than `rung`: a figure that is 90% exact is
   *  still not an exact figure. */
  hasInferred: boolean
  /** No rung holds 90% or more, so a single label understates the spread. */
  mixed: boolean
}

const EMPTY: Record<AttributionRung, Micros> = {
  exact: micros(0),
  inferred_strong: micros(0),
  inferred_weak: micros(0),
  unattributed: micros(0),
}

export function readAttribution(
  attribution: Partial<Record<AttributionRung, number>> | undefined,
): AttributionReading {
  const breakdown = { ...EMPTY }
  let total = 0

  for (const rung of RUNGS) {
    const value = attribution?.[rung]
    if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
      breakdown[rung] = micros(value)
      total += breakdown[rung]
    }
  }

  // No breakdown at all is not "exact" -- it is a figure that carries no
  // attribution claim, which is the unattributed rung.
  if (total === 0) {
    return {
      rung: 'unattributed',
      breakdown,
      total: micros(0),
      hasInferred: false,
      mixed: false,
    }
  }

  let rung: AttributionRung = 'unattributed'
  let best = -1
  for (const candidate of RUNGS) {
    if (breakdown[candidate] > best) {
      best = breakdown[candidate]
      rung = candidate
    }
  }

  return {
    rung,
    breakdown,
    total: micros(total),
    hasInferred: breakdown.exact < total,
    mixed: best / total < 0.9,
  }
}

export function readMetricAttribution(metric: Metric): AttributionReading {
  return readAttribution(metric.attribution)
}
