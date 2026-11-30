/* The spend-flow Sankey: API graph -> ECharts-ready data.
 *
 * `analytics.queries.spend_flow` already does the top-8-per-axis + `__other__`
 * fold in SQL/Python -- nothing here re-shapes cost, only presentation. Colour
 * comes back as a CSS var *token* (`fillFor`), never resolved: ECharts renders
 * to canvas where `var()` never resolves, so the component that owns the
 * canvas resolves the token and rebuilds on a theme change, the same split
 * `CostOverTimeChart.vue` uses. */

import type { SpendFlowGraph, SpendFlowNode, SpendFlowNodeKind } from '@/api/types'
import { formatUsdCompact, micros, usdNumber } from './format'
import { fillFor, shortModel } from './series'

/** Mirrors `attribution.buckets`/`analytics.queries.OTHER` on the backend.
 *  Reserved node names that must never be offered as a click-to-filter value:
 *  none of them names a real model, developer, repository or service. */
export const SPEND_FLOW_OTHER = '__other__'
export const SPEND_FLOW_UNALLOCATED = '__unallocated__'
export const SPEND_FLOW_WITHHELD = '__withheld__'

const RESERVED_SPEND_FLOW_KEYS: ReadonlySet<string> = new Set([
  SPEND_FLOW_OTHER,
  SPEND_FLOW_UNALLOCATED,
  SPEND_FLOW_WITHHELD,
])

export function isReservedSpendFlowKey(name: string): boolean {
  return RESERVED_SPEND_FLOW_KEYS.has(name)
}

/** `${kind}:${name}` -> `name`. Node ids are namespaced by kind so a repo and
 *  a model can never collide inside one flow's combined node list; splitting
 *  only on the first colon keeps a repo key's own `/` and `#pr` intact. */
export function rawNodeName(id: string): string {
  const at = id.indexOf(':')
  return at === -1 ? id : id.slice(at + 1)
}

/** Which URL param (if any) a click on this node should drive. Only `model`
 *  and `repo` are shared filters other panels read (`lib/urlState.ts`); a
 *  developer or service node highlights locally and writes nothing, and a
 *  reserved bucket (`__other__`, `__unallocated__`, `__withheld__`) is not a
 *  real value anything else on the page could filter to. */
export function spendFlowFilterKey(
  kind: SpendFlowNodeKind,
  name: string,
): 'model' | 'repo' | null {
  if (isReservedSpendFlowKey(name)) return null
  if (kind === 'model') return 'model'
  if (kind === 'repo') return 'repo'
  return null
}

export interface SpendFlowChartNode {
  /** The full API id -- what ECharts uses as node identity and what a link's
   *  `source`/`target` already references verbatim (post-materiality-fold, a
   *  folded node's id becomes its side's `${kind}:__other__`). */
  id: string
  /** What a human reads, money included: `Opus 5 · $8.9k`. A spend diagram
   *  that doesn't show money is the thing this rebuild exists to fix. */
  label: string
  kind: SpendFlowNodeKind
  valueUsd: number
  /** A CSS var token (e.g. `rgb(var(--series-2-fill-rgb))`), unresolved. */
  colorToken: string
  filterKey: 'model' | 'repo' | null
  filterValue: string
}

export interface SpendFlowChartLink {
  source: string
  target: string
  valueUsd: number
}

export interface SpendFlowChartData {
  nodes: SpendFlowChartNode[]
  links: SpendFlowChartLink[]
  /** Whether either axis conserves to zero total -- the empty-state signal,
   *  since an API response with no rows still returns `{nodes: [], links: []}`
   *  rather than an absent block. */
  totalUsd: number
}

const RESERVED_LABELS: Readonly<Record<string, string>> = {
  [SPEND_FLOW_OTHER]: 'Other',
  [SPEND_FLOW_UNALLOCATED]: 'Unallocated',
  [SPEND_FLOW_WITHHELD]: 'Withheld',
}

/** `github.com/acme/checkout` -> `acme/checkout`; `github.com/acme/checkout#42`
 *  -> `acme/checkout#42`. The host is constant across every row this diagram
 *  can ever show, so it is noise, not information -- but only the first
 *  path segment is stripped, and only when it looks like a host (contains a
 *  dot), so a hostless local key (`rootcommit:<sha>`) round-trips unchanged. */
function stripRepoHost(name: string): string {
  const slash = name.indexOf('/')
  if (slash === -1) return name
  const host = name.slice(0, slash)
  return host.includes('.') ? name.slice(slash + 1) : name
}

/** Text only, no money -- `buildSpendFlowChart` appends the amount once the
 *  post-fold value is final, so a folded node's label reflects its merged
 *  total rather than the pre-fold amount of whichever node happened to seed
 *  the bucket. */
function baseLabel(node: SpendFlowNode): string {
  const reserved = RESERVED_LABELS[node.label]
  if (reserved) return reserved
  if (node.kind === 'model') return shortModel(node.label)
  if (node.kind === 'repo') return stripRepoHost(node.label)
  return node.label
}

/** A colour slot per node, keyed by kind so two axes never fight over the same
 *  hash space: a model gets the shared model palette (`fillFor` already pins
 *  Opus/Sonnet/Haiku/etc.), everything else hashes on `<kind>:<name>` so a
 *  repo named the same as a model never lands on its colour by coincidence. */
function colorTokenFor(kind: SpendFlowNodeKind, rawLabel: string): string {
  if (kind === 'model') return fillFor(rawLabel)
  return fillFor(`${kind}:${rawLabel}`)
}

/** A node below this share of its own side's total folds into that side's
 *  `__other__` bucket. Distinct from (and applied after) the backend's
 *  top-8-per-axis fold: a graph can easily have 8 "real" nodes where the 8th
 *  is 0.3% of the total, with a label that collides with its neighbours the
 *  moment the panel is 320px tall. That is a modelling problem, not a
 *  styling one, so it is fixed here rather than by shrinking the font. */
const MATERIALITY_SHARE = 0.02

interface FoldableNode {
  id: string
  kind: SpendFlowNodeKind
  rawName: string
  label: string
  valueUsd: number
  colorToken: string
}

/** Folds every node under `MATERIALITY_SHARE` of its side's total into that
 *  side's `__other__` node (creating one if the side doesn't already have
 *  one from the backend's top-8 fold, merging into it if it does), then
 *  remaps and re-aggregates the links to match. Total cost is conserved: a
 *  folded node's value moves, it never disappears. */
function foldImmaterialNodes(
  nodes: FoldableNode[],
  links: SpendFlowChartLink[],
): { nodes: FoldableNode[]; links: SpendFlowChartLink[] } {
  const sideTotals = new Map<SpendFlowNodeKind, number>()
  for (const node of nodes) {
    sideTotals.set(node.kind, (sideTotals.get(node.kind) ?? 0) + node.valueUsd)
  }

  // Keyed by id, not pushed to an array-and-scanned: `nodes`' iteration order
  // is the API's, not sorted by materiality, so the backend's own `__other__`
  // node for a side can appear before *or* after the immaterial node that
  // first triggers a fold into it. A map makes the merge order-independent
  // instead of silently duplicating the bucket when it comes second.
  const keptById = new Map<string, FoldableNode>()
  const idRemap = new Map<string, string>()

  function mergeIntoOther(kind: SpendFlowNodeKind, amount: number): string {
    const id = `${kind}:${SPEND_FLOW_OTHER}`
    const existing = keptById.get(id)
    if (existing) existing.valueUsd += amount
    else {
      keptById.set(id, {
        id,
        kind,
        rawName: SPEND_FLOW_OTHER,
        label: RESERVED_LABELS[SPEND_FLOW_OTHER]!,
        valueUsd: amount,
        colorToken: colorTokenFor(kind, SPEND_FLOW_OTHER),
      })
    }
    return id
  }

  for (const node of nodes) {
    if (isReservedSpendFlowKey(node.rawName)) {
      // Never folds further, but may already have received immaterial spend
      // from an earlier iteration -- merge into a copy rather than overwrite,
      // so that spend is not silently dropped, and the caller's own `nodes`
      // entry is never mutated.
      const existing = keptById.get(node.id)
      if (existing) existing.valueUsd += node.valueUsd
      else keptById.set(node.id, { ...node })
      continue
    }
    const sideTotal = sideTotals.get(node.kind) ?? 0
    const share = sideTotal > 0 ? node.valueUsd / sideTotal : 1
    if (share < MATERIALITY_SHARE) {
      idRemap.set(node.id, mergeIntoOther(node.kind, node.valueUsd))
    } else {
      keptById.set(node.id, node)
    }
  }

  if (idRemap.size === 0) return { nodes: [...keptById.values()], links }

  const rolled = new Map<string, SpendFlowChartLink>()
  for (const link of links) {
    const source = idRemap.get(link.source) ?? link.source
    const target = idRemap.get(link.target) ?? link.target
    const key = `${source} ${target}`
    const existing = rolled.get(key)
    if (existing) existing.valueUsd += link.valueUsd
    else rolled.set(key, { source, target, valueUsd: link.valueUsd })
  }

  return { nodes: [...keptById.values()], links: [...rolled.values()] }
}

export function buildSpendFlowChart(graph: SpendFlowGraph | undefined): SpendFlowChartData {
  if (!graph || graph.nodes.length === 0) {
    return { nodes: [], links: [], totalUsd: 0 }
  }

  const rawNodes: FoldableNode[] = graph.nodes.map((node) => ({
    id: node.id,
    kind: node.kind,
    rawName: rawNodeName(node.id),
    label: baseLabel(node),
    valueUsd: usdNumber(micros(node.cost_usd_micros)),
    colorToken: colorTokenFor(node.kind, node.label),
  }))

  const rawLinks: SpendFlowChartLink[] = graph.links.map((link) => ({
    source: link.source,
    target: link.target,
    valueUsd: usdNumber(micros(link.cost_usd_micros)),
  }))

  const { nodes: foldedNodes, links } = foldImmaterialNodes(rawNodes, rawLinks)

  // `node.rawName` already carries the right identity post-fold -- a kept
  // node's own name, or `__other__` for a merged bucket -- so the filter key
  // derived from it is correctly `null` for a fold the moment it happens,
  // never a stale reference to whichever node first seeded the bucket.
  const nodes: SpendFlowChartNode[] = foldedNodes.map((node) => ({
    id: node.id,
    // The amount is appended last, off the post-fold value, so `Other`
    // reads the money that actually landed in that bucket.
    label: `${node.label} · ${formatUsdCompact(micros(Math.round(node.valueUsd * 1_000_000)))}`,
    kind: node.kind,
    valueUsd: node.valueUsd,
    colorToken: node.colorToken,
    filterKey: spendFlowFilterKey(node.kind, node.rawName),
    filterValue: node.rawName,
  }))

  const totalUsd = links.reduce((sum, link) => sum + link.valueUsd, 0)

  return { nodes, links, totalUsd }
}
