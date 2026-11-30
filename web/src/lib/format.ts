/* The only place money is divided.
 *
 * Cost crosses the wire as integer micros (invariant 4). A `number` that has
 * been through `/ 1e6` somewhere in a component is indistinguishable from one
 * that has not, so the branded `Micros` type makes the conversion a place you
 * have to walk through rather than a convention you have to remember. */

export type Micros = number & { readonly __brand: 'micros' }

/** The one entry point. Non-finite input is a bug upstream, not a `NaN` cell. */
export function micros(raw: number): Micros {
  if (!Number.isFinite(raw)) {
    throw new TypeError(`micros() got a non-finite value: ${raw}`)
  }
  return Math.round(raw) as Micros
}

export const ZERO_MICROS = 0 as Micros

const MICROS_PER_USD = 1_000_000

// U+2212 MINUS SIGN, not U+002D HYPHEN-MINUS. In tabular figures a hyphen is
// narrower than '+', so a column of deltas visibly fails to align without it.
export const MINUS = '−'
export const PLUS = '+'

// The four non-zero null-ish glyphs. Conflating any two of them turns a policy
// decision into what reads as a rendering failure.
export const EM_DASH = '—' // no data
export const MIDDLE_DOT = '·' // not applicable
export const CIRCLED_SLASH = '⊘' // suppressed

export type NullState = 'zero' | 'no-data' | 'not-applicable' | 'suppressed' | 'unattributed'

export type BetterDirection = 'up' | 'down' | 'neutral'
export type Tone = 'good' | 'bad' | 'flat'
export type Movement = 'up' | 'down' | 'flat'

// -- money -------------------------------------------------------------------

const usdGrouped = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

export interface MoneyOptions {
  /** Prefixes '~'. Orthogonal to attribution: a figure can be exact-attribution
   *  and estimated-cost at once, and the two markings must read independently. */
  estimated?: boolean
  /** Render 0 as '$0.00' rather than deferring to a null state. */
  showZero?: boolean
}

export function formatUsd(value: Micros, options: MoneyOptions = {}): string {
  const usd = value / MICROS_PER_USD
  const prefix = options.estimated ? '~' : ''
  const sign = usd < 0 ? MINUS : ''
  const magnitude = Math.abs(usd)

  // Rounding $0.004 to '$0.00' claims we measured nothing. We measured
  // something small, and the reader needs to be able to tell those apart.
  if (magnitude > 0 && magnitude < 0.005) {
    return `${prefix}${sign}<$0.01`
  }
  return `${prefix}${sign}${usdGrouped.format(magnitude)}`
}

const COMPACT_STEPS = [
  { limit: 1_000_000_000, suffix: 'B' },
  { limit: 1_000_000, suffix: 'M' },
  { limit: 1_000, suffix: 'k' },
] as const

/** Axis labels and dense chips only. Never a figure someone reconciles against
 *  an invoice -- '$18.4k' cannot be added up. */
export function formatUsdCompact(value: Micros, options: MoneyOptions = {}): string {
  const usd = value / MICROS_PER_USD
  const prefix = options.estimated ? '~' : ''
  const sign = usd < 0 ? MINUS : ''
  const magnitude = Math.abs(usd)

  // Zero gets no decimals: an axis reading $0.00, $100, $200 has one label
  // shaped differently from the rest, which is all a reader notices.
  if (magnitude === 0) return `${prefix}$0`

  for (const step of COMPACT_STEPS) {
    if (magnitude >= step.limit) {
      const scaled = magnitude / step.limit
      const digits = scaled < 10 ? 1 : 0
      return `${prefix}${sign}$${scaled.toFixed(digits)}${step.suffix}`
    }
  }
  return `${prefix}${sign}$${magnitude.toFixed(magnitude < 10 ? 2 : 0)}`
}

/** Micros as a plain float, for a chart's value axis. The only sanctioned way
 *  a raw number reaches ECharts. */
export function usdNumber(value: Micros): number {
  return value / MICROS_PER_USD
}

// -- counts ------------------------------------------------------------------

const counts = new Intl.NumberFormat('en-US')

export function formatCount(value: number): string {
  return counts.format(Math.round(value))
}

/** Millisecond durations, as a human reads a stopwatch rather than a counter.
 *  Below a second the raw milliseconds are the informative digits; above a
 *  minute, minutes and seconds -- a session's own turns rarely run longer. */
export function formatDuration(ms: number): string {
  const magnitude = Math.abs(ms)
  if (magnitude < 1000) return `${Math.round(ms)}ms`

  const seconds = ms / 1000
  if (magnitude < 60_000) return `${seconds.toFixed(magnitude < 10_000 ? 2 : 1)}s`

  const totalSeconds = Math.round(seconds)
  const minutes = Math.floor(totalSeconds / 60)
  const remainder = totalSeconds % 60
  return `${minutes}m ${remainder}s`
}

export function formatTokens(value: number): string {
  const magnitude = Math.abs(value)
  // Full digits below a million: 999,580 is readable and exact, while "1000k"
  // is neither. Compact only where the digits stop carrying information.
  if (magnitude < 1_000_000) return formatCount(value)

  for (const step of COMPACT_STEPS) {
    if (step.limit < 1_000_000) continue
    if (magnitude >= step.limit) {
      const scaled = magnitude / step.limit
      // Two decimals at most, and no trailing zeros: 1.51M, 15.2M, 3M.
      const text = scaled.toFixed(2).replace(/\.?0+$/, '')
      return `${value < 0 ? MINUS : ''}${text}${step.suffix}`
    }
  }
  return formatCount(value)
}

// -- percentages -------------------------------------------------------------

export function formatPercent(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return EM_DASH
  const sign = value < 0 ? MINUS : ''
  return `${sign}${Math.abs(value).toFixed(digits)}%`
}

/** A share of a whole, e.g. 3 of 4 -> '75%'. A zero denominator has no answer,
 *  which is not the same as 0%. */
export function formatShare(part: number, whole: number, digits = 0): string {
  if (whole === 0) return EM_DASH
  return formatPercent((100 * part) / whole, digits)
}

// -- direction ---------------------------------------------------------------

export interface Delta {
  /** Signed percentage change, or null when there is no comparable baseline. */
  percent: number | null
  /** Where the number went. Independent of whether that is good. */
  movement: Movement
  /** Whether that movement is good, given the metric's `betterDirection`. */
  tone: Tone
  /** Pre-signed, e.g. '+12.3%' or '−12.3%'. */
  text: string
  /** The arrow points at the numeric change, never at the verdict. */
  arrow: string
}

const FLAT_EPSILON = 0.05 // percentage points; below this a delta is noise

export function delta(
  current: number,
  previous: number,
  betterDirection: BetterDirection = 'neutral',
): Delta {
  if (!Number.isFinite(previous) || previous === 0) {
    return { percent: null, movement: 'flat', tone: 'flat', text: EM_DASH, arrow: '' }
  }

  const percent = (100 * (current - previous)) / Math.abs(previous)
  const movement: Movement =
    Math.abs(percent) < FLAT_EPSILON ? 'flat' : percent > 0 ? 'up' : 'down'

  // The whole point of `betterDirection`: a cost falling 12% is good, and the
  // component must not have to know that cost is a metric where down is good.
  let tone: Tone = 'flat'
  if (movement !== 'flat' && betterDirection !== 'neutral') {
    tone = movement === betterDirection ? 'good' : 'bad'
  }

  const sign = percent < 0 ? MINUS : percent > 0 ? PLUS : ''
  const text = movement === 'flat' ? `${PLUS}0.0%` : `${sign}${Math.abs(percent).toFixed(1)}%`
  const arrow = movement === 'up' ? '↑' : movement === 'down' ? '↓' : '→'

  return { percent, movement, tone, text, arrow }
}

// -- dates -------------------------------------------------------------------

const dayShort = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric' })
const dayWithYear = new Intl.DateTimeFormat('en-US', {
  year: 'numeric',
  month: 'short',
  day: 'numeric',
})
const timestamp = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
})

/** ISO dates are parsed as UTC noon so a browser west of Greenwich does not
 *  render every day one earlier. */
export function parseDay(iso: string): Date {
  return new Date(`${iso.slice(0, 10)}T12:00:00Z`)
}

export function formatDay(iso: string): string {
  return dayShort.format(parseDay(iso))
}

export function formatDayLong(iso: string): string {
  return dayWithYear.format(parseDay(iso))
}

export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return EM_DASH
  const parsed = new Date(iso)
  return Number.isNaN(parsed.getTime()) ? EM_DASH : timestamp.format(parsed)
}

export function toIsoDay(date: Date): string {
  return date.toISOString().slice(0, 10)
}

export function daysAgo(count: number, from: Date = new Date()): string {
  const out = new Date(from)
  out.setUTCDate(out.getUTCDate() - count)
  return toIsoDay(out)
}

// -- misc --------------------------------------------------------------------

/** `github.com/acme/billing` -> `acme/billing`. The host is noise in a column
 *  where every row shares it. */
export function shortRepo(repoKey: string): string {
  const parts = repoKey.split('/').filter(Boolean)
  return parts.length > 2 ? parts.slice(-2).join('/') : repoKey
}

export function pluralize(count: number, singular: string, plural = `${singular}s`): string {
  return count === 1 ? singular : plural
}
