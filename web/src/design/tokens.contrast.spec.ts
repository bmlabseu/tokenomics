/// <reference types="node" />
/* Palette contrast: each theme's 8-hue categorical series against its own
 * surface, computed WCAG 2 style (relative luminance on linearised sRGB,
 * (L1+0.05)/(L2+0.05)), asserting >= 3:1 -- the "graphical object" floor
 * WCAG 1.4.11 sets for a chart swatch, not the 4.5:1 text floor.
 *
 * `tokens.css` is parsed as data rather than imported, the same
 * fixtures-as-data approach the repo's golden-fixture tests use elsewhere:
 * a plain regex/brace-matching read means this test exercises the actual
 * shipped values, and can never drift onto a stale copy pasted in here.
 *
 * A swatch fails to reach the bar, this test must fail loudly naming it --
 * never quietly lower the threshold to make it pass. */
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, expect, it } from 'vitest'

// Not a `?raw` import: the project's `@tailwindcss/vite` plugin claims every
// `.css` module (including `?raw` ones) and returns its own processed --
// here, empty -- output rather than the literal source, since this file has
// no `@import "tailwindcss"` for it to expand. A direct `fs` read is the only
// way to get the actual bytes that ship. This file runs under Vitest (Node),
// never in the browser bundle, so a Node built-in here is safe.
const TOKENS_PATH = join(dirname(fileURLToPath(import.meta.url)), 'tokens.css')
const css = readFileSync(TOKENS_PATH, 'utf8')

const SERIES_COUNT = 8

type Rgb = readonly [number, number, number]

/** Finds `selector { ... }` and returns the `...`, matching braces so a
 *  block containing nested rules (e.g. `:root:not(...) { ... }`) is not
 *  truncated at the first `}` encountered. */
function extractBlock(css: string, selector: RegExp): string {
  const match = selector.exec(css)
  if (!match) throw new Error(`selector not found in tokens.css: ${selector}`)
  const openBrace = css.indexOf('{', match.index)
  let depth = 0
  let index = openBrace
  for (; index < css.length; index += 1) {
    if (css[index] === '{') depth += 1
    else if (css[index] === '}') {
      depth -= 1
      if (depth === 0) break
    }
  }
  return css.slice(openBrace + 1, index)
}

function rgbToken(block: string, name: string): Rgb {
  const match = new RegExp(`--${name}:\\s*(\\d+)\\s+(\\d+)\\s+(\\d+)`).exec(block)
  if (!match) throw new Error(`token not found: --${name}`)
  return [Number(match[1]), Number(match[2]), Number(match[3])]
}

// WCAG relative luminance: sRGB -> linear, then the standard weights.
function srgbToLinear(channel: number): number {
  const c = channel / 255
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function relativeLuminance([r, g, b]: Rgb): number {
  return 0.2126 * srgbToLinear(r) + 0.7152 * srgbToLinear(g) + 0.0722 * srgbToLinear(b)
}

function contrastRatio(a: number, b: number): number {
  const lighter = Math.max(a, b)
  const darker = Math.min(a, b)
  return (lighter + 0.05) / (darker + 0.05)
}

const CONTRAST_FLOOR = 3

// The base `:root { ... }` block carries the light-theme values (this is the
// first `:root` in the file; a second, later one only declares the solid
// `--x: rgb(var(--x-rgb))` companions and has no series tokens in it, so the
// "first match" here is not incidental).
const lightBlock = extractBlock(css, /:root\s*\{/)
// The explicit dark toggle. (`tokens.css:79-123`'s `@media` block carries the
// same values duplicated verbatim -- see item 11 -- so either is a faithful
// read; this one has a selector simple enough for `extractBlock` to anchor
// on without matching the media query wrapper too.)
const darkBlock = extractBlock(css, /:root\[data-theme=['"]dark['"]\]\s*\{/)

interface ThemeCase {
  name: string
  block: string
}

const THEMES: readonly ThemeCase[] = [
  { name: 'light', block: lightBlock },
  { name: 'dark', block: darkBlock },
]

describe('categorical series contrast against their own theme surface', () => {
  for (const { name, block } of THEMES) {
    const surfaceLuminance = relativeLuminance(rgbToken(block, 'surface-rgb'))

    it(`every series-N-fill swatch reaches ${CONTRAST_FLOOR}:1 against the ${name} surface`, () => {
      const failures: string[] = []

      for (let n = 1; n <= SERIES_COUNT; n += 1) {
        const fill = rgbToken(block, `series-${n}-fill-rgb`)
        const ratio = contrastRatio(relativeLuminance(fill), surfaceLuminance)
        if (ratio < CONTRAST_FLOOR) {
          failures.push(
            `series-${n}-fill-rgb (${fill.join(' ')}) on ${name} surface: ${ratio.toFixed(2)}:1`,
          )
        }
      }

      expect(failures, failures.join('\n')).toEqual([])
    })
  }
})
