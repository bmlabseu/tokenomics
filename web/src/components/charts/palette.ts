/* One palette reader for every ECharts canvas.
 *
 * `CostOverTimeChart.vue` and `SpendFlowChart.vue` used to each carry a
 * byte-identical `readPalette()` plus their own hardcoded light-theme hex
 * fallback (`{ink:'#000',muted:'#666',line:'#ddd',surface:'#fff'}`) -- a
 * dark-mode user on a slow paint got a white tooltip for one frame. This is
 * the one copy, with fallbacks that are themselves theme-correct instead of
 * always-light.
 *
 * ECharts renders to canvas, where `var(--x)` never resolves, so every chart
 * colour still has to be read out of the computed style at build time
 * (`resolveToken`, in `lib/series.ts`) and rebuilt on a theme change -- that
 * part is unavoidable. What this module adds is the second trigger neither
 * chart had: `watch(() => theme.choice)` only fires on an explicit toggle, so
 * a user on `system` who flips their OS theme gets a repainted page and a
 * stale canvas. A `matchMedia('(prefers-color-scheme: dark)')` listener
 * covers that case, and is a no-op once the user pins a side. */

import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { resolveToken } from '@/lib/series'
import { useThemeStore } from '@/stores/theme'

export interface ChartPalette {
  ink: string
  muted: string
  line: string
  surface: string
}

/* Inter as a bare string falls back to the browser default (not necessarily a
 * sans-serif) the moment the woff2 fails to load or hasn't painted yet --
 * canvas text has no CSS cascade to inherit a fallback from, so the stack has
 * to be spelled out at every use site. One export, so all six call sites (two
 * charts times three-ish label/tooltip/legend spots) name the same stack. */
export const CHART_FONT_FAMILY =
  "'Inter Variable', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"

// Verbatim `tokens.css` light-theme values, so a `resolveToken` miss (styles
// not painted yet, or a test environment with no stylesheet at all) degrades
// to the *correct* theme instead of a hardcoded light one.
const LIGHT_FALLBACK: ChartPalette = {
  ink: 'rgb(10 10 10)',
  muted: 'rgb(108 108 108)',
  line: 'rgb(229 229 229)',
  surface: 'rgb(255 255 255)',
}

// Verbatim `tokens.css` dark-theme values (`:root[data-theme='dark']`).
const DARK_FALLBACK: ChartPalette = {
  ink: 'rgb(250 250 250)',
  muted: 'rgb(163 163 163)',
  line: 'rgb(41 41 41)',
  surface: 'rgb(36 36 36)',
}

function prefersDark(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-color-scheme: dark)').matches
  )
}

function isDarkFor(choice: 'system' | 'light' | 'dark'): boolean {
  return choice === 'dark' || (choice === 'system' && prefersDark())
}

function readPalette(): ChartPalette {
  return {
    ink: resolveToken('rgb(var(--ink-strong-rgb))'),
    muted: resolveToken('rgb(var(--ink-muted-rgb))'),
    line: resolveToken('rgb(var(--line-rgb))'),
    surface: resolveToken('rgb(var(--surface-raised-rgb))'),
  }
}

/** Both charts call this once and consume `.palette`/`.fontFamily`. */
export function useChartPalette() {
  const theme = useThemeStore()
  const palette = ref<ChartPalette>(isDarkFor(theme.choice) ? DARK_FALLBACK : LIGHT_FALLBACK)

  function refresh() {
    palette.value = readPalette()
  }

  // Only re-reads on a system flip while the user is actually on 'system':
  // an explicit 'light'/'dark' choice already repaints via the `watch` below,
  // and this listener firing too would just read the same values twice.
  function onSystemChange() {
    if (theme.choice === 'system') refresh()
  }

  let media: MediaQueryList | undefined

  onMounted(() => {
    refresh()
    if (typeof window.matchMedia === 'function') {
      media = window.matchMedia('(prefers-color-scheme: dark)')
      media.addEventListener('change', onSystemChange)
    }
  })

  onBeforeUnmount(() => {
    media?.removeEventListener('change', onSystemChange)
  })

  watch(() => theme.choice, refresh)

  return { palette, fontFamily: CHART_FONT_FAMILY }
}
