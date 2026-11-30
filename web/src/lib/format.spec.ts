import { describe, expect, it } from 'vitest'

import {
  CIRCLED_SLASH,
  EM_DASH,
  MINUS,
  delta,
  formatCount,
  formatDuration,
  formatPercent,
  formatShare,
  formatTokens,
  formatUsd,
  formatUsdCompact,
  micros,
  shortRepo,
  usdNumber,
} from './format'

describe('micros', () => {
  it('rounds to an integer', () => {
    expect(micros(284_120.6)).toBe(284_121)
  })

  it('refuses non-finite input rather than producing a NaN cell', () => {
    expect(() => micros(Number.NaN)).toThrow(TypeError)
    expect(() => micros(Number.POSITIVE_INFINITY)).toThrow(TypeError)
  })
})

describe('formatUsd', () => {
  it('renders micros as dollars and cents', () => {
    expect(formatUsd(micros(284_120_000))).toBe('$284.12')
  })

  it('groups thousands', () => {
    expect(formatUsd(micros(1_842_500_000))).toBe('$1,842.50')
  })

  it('marks estimated with a tilde, and only when asked', () => {
    expect(formatUsd(micros(284_120_000), { estimated: true })).toBe('~$284.12')
    expect(formatUsd(micros(284_120_000), { estimated: false })).toBe('$284.12')
  })

  it('uses U+2212 MINUS for negative amounts, not a hyphen', () => {
    const rendered = formatUsd(micros(-500_000))
    expect(rendered).toBe(`${MINUS}$0.50`)
    expect(rendered).not.toContain('-')
  })

  it('says "less than a cent" rather than rounding a measurement to zero', () => {
    expect(formatUsd(micros(4_000))).toBe('<$0.01')
    expect(formatUsd(micros(0))).toBe('$0.00')
  })

  it('keeps the estimated marking on the sub-cent form', () => {
    expect(formatUsd(micros(4_000), { estimated: true })).toBe('~<$0.01')
  })
})

describe('formatUsdCompact', () => {
  it('abbreviates at each magnitude', () => {
    expect(formatUsdCompact(micros(1_842_000_000))).toBe('$1.8k')
    expect(formatUsdCompact(micros(2_500_000_000_000))).toBe('$2.5M')
  })

  it('keeps cents below ten dollars, where a rounded figure would be useless', () => {
    expect(formatUsdCompact(micros(4_250_000))).toBe('$4.25')
  })

  it('renders zero without decimals, so an axis has one label shape', () => {
    expect(formatUsdCompact(micros(0))).toBe('$0')
  })
})

describe('usdNumber', () => {
  it('is the one sanctioned conversion for a chart axis', () => {
    expect(usdNumber(micros(284_120_000))).toBeCloseTo(284.12, 6)
  })
})

describe('delta', () => {
  it('renders a cost fall as good when down is better', () => {
    const result = delta(880, 1000, 'down')
    expect(result.movement).toBe('down')
    expect(result.tone).toBe('good')
    expect(result.arrow).toBe('↓')
    expect(result.text).toBe(`${MINUS}12.0%`)
  })

  it('renders the same fall as bad when up is better', () => {
    const result = delta(880, 1000, 'up')
    expect(result.movement).toBe('down')
    expect(result.tone).toBe('bad')
    // The arrow follows the number, never the verdict.
    expect(result.arrow).toBe('↓')
  })

  it('leaves tone flat when the metric declares no better direction', () => {
    expect(delta(1200, 1000, 'neutral').tone).toBe('flat')
    expect(delta(1200, 1000, 'neutral').text).toBe('+20.0%')
  })

  it('uses MINUS, not HYPHEN-MINUS, so deltas align with "+"', () => {
    expect(delta(880, 1000, 'down').text.startsWith(MINUS)).toBe(true)
    expect(delta(880, 1000, 'down').text).not.toContain('-')
  })

  it('has no answer without a baseline', () => {
    expect(delta(100, 0, 'down').percent).toBeNull()
    expect(delta(100, 0, 'down').text).toBe(EM_DASH)
  })

  it('treats sub-noise movement as flat', () => {
    expect(delta(1000.2, 1000, 'down').movement).toBe('flat')
    expect(delta(1000.2, 1000, 'down').tone).toBe('flat')
  })
})

describe('formatPercent and formatShare', () => {
  it('renders a percentage with a MINUS for negatives', () => {
    expect(formatPercent(91.42)).toBe('91.4%')
    expect(formatPercent(-3.5)).toBe(`${MINUS}3.5%`)
  })

  it('has no answer for a null value or a zero denominator', () => {
    expect(formatPercent(null)).toBe(EM_DASH)
    expect(formatShare(5, 0)).toBe(EM_DASH)
  })

  it('computes a share without going through a float division in the caller', () => {
    expect(formatShare(3, 4)).toBe('75%')
  })
})

describe('counts and tokens', () => {
  it('groups counts', () => {
    expect(formatCount(1234567)).toBe('1,234,567')
  })

  it('keeps token counts exact below a million and abbreviates above it', () => {
    // Full digits below a million: 999,580 is readable and exact, whereas the
    // old thousands form rendered it as '1000k', which is neither.
    expect(formatTokens(940)).toBe('940')
    expect(formatTokens(1500)).toBe('1,500')
    expect(formatTokens(999_580)).toBe('999,580')
  })

  it('abbreviates to at most two decimals and drops trailing zeros', () => {
    expect(formatTokens(1_000_000)).toBe('1M')
    expect(formatTokens(1_510_000)).toBe('1.51M')
    expect(formatTokens(2_400_000)).toBe('2.4M')
    expect(formatTokens(15_234_567)).toBe('15.23M')
    expect(formatTokens(3_100_000_000)).toBe('3.1B')
  })
})

describe('formatDuration', () => {
  it('keeps sub-second durations in bare milliseconds', () => {
    expect(formatDuration(0)).toBe('0ms')
    expect(formatDuration(430)).toBe('430ms')
  })

  it('renders seconds with two decimals below ten and one above', () => {
    expect(formatDuration(1500)).toBe('1.50s')
    expect(formatDuration(9_800)).toBe('9.80s')
    expect(formatDuration(12_340)).toBe('12.3s')
  })

  it('switches to minutes and seconds at a minute', () => {
    expect(formatDuration(65_000)).toBe('1m 5s')
    expect(formatDuration(600_000)).toBe('10m 0s')
  })
})

describe('glyph constants', () => {
  it('keeps the five null-ish markers distinct', () => {
    const glyphs = new Set([EM_DASH, '·', CIRCLED_SLASH, MINUS, '0'])
    expect(glyphs.size).toBe(5)
  })
})

describe('shortRepo', () => {
  it('drops the host, which is noise in a column where every row shares it', () => {
    expect(shortRepo('github.com/acme/billing')).toBe('acme/billing')
    expect(shortRepo('acme/billing')).toBe('acme/billing')
  })
})
