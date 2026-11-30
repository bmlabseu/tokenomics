/* Categorical colour assignment.
 *
 * Positional assignment (first series gets hue 1) means a model changes colour
 * when a cheaper one drops out of the range, and the reader's memory of "the
 * teal band is Sonnet" quietly becomes wrong. So colour is a function of the
 * model name and nothing else: named families are pinned deliberately, and
 * anything unknown hashes to a stable slot. */

export const SERIES_SLOTS = 8

export type SeriesSlot = 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8

/** Matched in order against the lowercased model id. Only families we price. */
const PINNED: ReadonlyArray<[RegExp, SeriesSlot]> = [
  [/opus/, 1],
  [/sonnet/, 2],
  [/haiku/, 3],
  [/gpt-/, 4],
  [/llama/, 5],
  [/gemini/, 6],
]

/** FNV-1a. Any stable hash works; what matters is that it does not depend on
 *  what else is in the chart. */
function hash(value: string): number {
  let h = 0x811c9dc5
  for (let index = 0; index < value.length; index += 1) {
    h ^= value.charCodeAt(index)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return h
}

export function slotFor(model: string): SeriesSlot {
  const key = model.trim().toLowerCase()
  for (const [pattern, slot] of PINNED) {
    if (pattern.test(key)) return slot
  }
  // Slots 7 and 8 are kept free for the unpinned tail so an unknown model can
  // never collide with Opus.
  return ((hash(key) % 2) + 7) as SeriesSlot
}

export function fillFor(model: string): string {
  return `rgb(var(--series-${slotFor(model)}-fill-rgb))`
}

export function textFor(model: string): string {
  return `rgb(var(--series-${slotFor(model)}-text-rgb))`
}

/** `anthropic/claude-sonnet-4-20250514` -> `claude-sonnet-4-20250514`. */
export function modelFromSku(sku: string | null | undefined): string {
  if (!sku) return 'unknown'
  const slash = sku.lastIndexOf('/')
  return slash === -1 ? sku : sku.slice(slash + 1)
}

/** Trims the training-date suffix models carry, which is noise in a legend. */
/* The tail the API folds together when a chart would otherwise carry a series
 * per model. It travels as a sentinel key rather than the word "other" so it
 * cannot be confused with a model genuinely named that -- which means it is
 * also the one string here that must never reach a legend verbatim.
 * Mirrors `OTHER` in backend/analytics/queries.py. */
export const OTHER = '__other__'

/** Bedrock namespaces the same model under a different id
 *  (`anthropic.claude-sonnet-4-6-v1:0` vs. `claude-sonnet-4-6-20260115`), and
 *  the two are genuinely different price rows -- one bills through Anthropic,
 *  the other through AWS. Stripping both the vendor prefix and the `-v1:0`
 *  suffix used to collapse them onto the identical label; keep the hosting
 *  marker instead so two rows never share a name. */
const BEDROCK_ID = /^(?:anthropic|mistral)\./

export function shortModel(model: string): string {
  if (model === OTHER) return 'Other'

  const isBedrock = BEDROCK_ID.test(model)
  const base = model
    .replace(BEDROCK_ID, '')
    .replace(/-v\d+:\d+$/, '')
    .replace(/-\d{8}$/, '')
    .replace(/^claude-/, '')

  return isBedrock ? `${base} · Bedrock` : base
}

/** Resolves the token to a concrete colour. ECharts renders to canvas, where a
 *  `var()` string never resolves -- so every chart colour is read out of the
 *  computed style at build time and rebuilt on a theme change. */
export function resolveToken(
  token: string,
  root: HTMLElement = document.documentElement,
): string {
  const name = token.match(/var\((--[^)]+)\)/)?.[1]
  if (!name) return token
  const value = getComputedStyle(root).getPropertyValue(name).trim()
  if (!value) return token
  return token.startsWith('rgb(') ? `rgb(${value})` : value
}

/** Which vendor a model id belongs to.
 *
 * Prefix matching on the id rather than a lookup table of every model: a new
 * `claude-opus-6` should read as Claude on the day it ships, not as unknown. */
const PROVIDER_PREFIXES: ReadonlyArray<readonly [string, string]> = [
  // Bedrock namespaces the vendor into the model id (`anthropic.claude-...`),
  // and these sort before the bare prefixes so they are not read as the vendor
  // serving them directly. The vendor is still Anthropic or Mistral, but the
  // invoice comes from AWS, and "who am I paying" is what this column is read
  // for. Matched by an explicit prefix rather than "has a dot", because
  // `gemini-2.5-pro` has one too.
  ['anthropic.', 'Bedrock'],
  ['mistral.', 'Bedrock'],
  ['claude-', 'Claude'],
  ['gpt-', 'GPT'],
  ['o1', 'GPT'],
  ['o3', 'GPT'],
  ['gemini-', 'Gemini'],
  ['mistral-', 'Mistral'],
  ['ministral-', 'Mistral'],
  ['codestral', 'Mistral'],
  ['deepseek-', 'DeepSeek'],
  ['kimi-', 'Kimi'],
]

export function providerOf(model: string): string {
  if (model === OTHER) return 'Other'
  const found = PROVIDER_PREFIXES.find(([prefix]) => model.startsWith(prefix))
  return found ? found[1] : model
}

/** How to name a row's models.
 *
 * One vendor: name the models, because "Claude" tells a reader nothing they
 * did not already assume. More than one: name the vendors, because a mixed row
 * is interesting for being mixed, and six model ids is a wall of text. */
export function modelSummary(models: readonly string[]): string {
  if (!models.length) return '—'
  const providers = [...new Set(models.map(providerOf))]
  if (providers.length > 1) return providers.join(', ')
  return models.map(shortModel).join(', ')
}
