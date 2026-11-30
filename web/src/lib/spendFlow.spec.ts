import { describe, expect, it } from 'vitest'

import type { SpendFlowGraph } from '@/api/types'
import {
  buildSpendFlowChart,
  isReservedSpendFlowKey,
  rawNodeName,
  spendFlowFilterKey,
  SPEND_FLOW_OTHER,
  SPEND_FLOW_UNALLOCATED,
  SPEND_FLOW_WITHHELD,
} from './spendFlow'

describe('rawNodeName', () => {
  it('splits only on the first colon', () => {
    expect(rawNodeName('repo:github.com/acme/app')).toBe('github.com/acme/app')
    expect(rawNodeName('repo:github.com/acme/app#42')).toBe('github.com/acme/app#42')
  })

  it('returns the id unchanged when there is no kind prefix', () => {
    expect(rawNodeName('no-colon-here')).toBe('no-colon-here')
  })
})

describe('isReservedSpendFlowKey', () => {
  it('recognises all three reserved buckets', () => {
    expect(isReservedSpendFlowKey(SPEND_FLOW_OTHER)).toBe(true)
    expect(isReservedSpendFlowKey(SPEND_FLOW_UNALLOCATED)).toBe(true)
    expect(isReservedSpendFlowKey(SPEND_FLOW_WITHHELD)).toBe(true)
  })

  it('does not flag a real name that merely mentions one', () => {
    expect(isReservedSpendFlowKey('other-service')).toBe(false)
  })
})

describe('spendFlowFilterKey', () => {
  it('maps model and repo nodes to their shared URL param', () => {
    expect(spendFlowFilterKey('model', 'claude-sonnet-4-5')).toBe('model')
    expect(spendFlowFilterKey('repo', 'github.com/acme/app')).toBe('repo')
  })

  it('never offers a developer or service node as a cross-panel filter', () => {
    expect(spendFlowFilterKey('developer', 'dev-1')).toBeNull()
    expect(spendFlowFilterKey('service', 'invoice-extractor')).toBeNull()
  })

  it('refuses a reserved bucket even on a filterable axis', () => {
    expect(spendFlowFilterKey('model', SPEND_FLOW_OTHER)).toBeNull()
    expect(spendFlowFilterKey('repo', SPEND_FLOW_UNALLOCATED)).toBeNull()
  })
})

describe('buildSpendFlowChart', () => {
  const graph: SpendFlowGraph = {
    nodes: [
      {
        id: 'model:claude-sonnet-4-5',
        kind: 'model',
        label: 'claude-sonnet-4-5',
        cost_usd_micros: 1_000_000,
      },
      { id: 'model:__other__', kind: 'model', label: SPEND_FLOW_OTHER, cost_usd_micros: 200_000 },
      {
        id: 'repo:github.com/acme/app',
        kind: 'repo',
        label: 'github.com/acme/app',
        cost_usd_micros: 1_200_000,
      },
    ],
    links: [
      {
        source: 'model:claude-sonnet-4-5',
        target: 'repo:github.com/acme/app',
        cost_usd_micros: 1_000_000,
      },
      { source: 'model:__other__', target: 'repo:github.com/acme/app', cost_usd_micros: 200_000 },
    ],
  }

  it('converts micros to dollars for both nodes and links', () => {
    const chart = buildSpendFlowChart(graph)
    expect(chart.nodes.find((n) => n.id === 'model:claude-sonnet-4-5')?.valueUsd).toBe(1)
    expect(chart.links[0]?.valueUsd).toBe(1)
    expect(chart.totalUsd).toBe(1.2)
  })

  it('gives the reserved-tail node a human label plus its money, but a reserved filterValue', () => {
    const chart = buildSpendFlowChart(graph)
    const other = chart.nodes.find((n) => n.id === 'model:__other__')
    // A spend diagram must show money -- every node label carries its amount,
    // compact, appended after the name.
    expect(other?.label).toBe('Other · $0.20')
    expect(other?.filterKey).toBeNull()
    expect(other?.filterValue).toBe(SPEND_FLOW_OTHER)
  })

  it('appends compact money to a normal node label too', () => {
    const chart = buildSpendFlowChart(graph)
    const model = chart.nodes.find((n) => n.id === 'model:claude-sonnet-4-5')
    expect(model?.label).toBe('sonnet-4-5 · $1.00')
  })

  it('passes link source/target through unchanged, matching node ids', () => {
    const chart = buildSpendFlowChart(graph)
    const nodeIds = new Set(chart.nodes.map((n) => n.id))
    for (const link of chart.links) {
      expect(nodeIds.has(link.source)).toBe(true)
      expect(nodeIds.has(link.target)).toBe(true)
    }
  })

  it('assigns the same colour token to two nodes of the same kind and name', () => {
    const chart = buildSpendFlowChart(graph)
    const repo = chart.nodes.find((n) => n.id === 'repo:github.com/acme/app')
    expect(repo?.colorToken).toMatch(/^rgb\(var\(--series-\d-fill-rgb\)\)$/)
  })

  it('returns an empty, zero-total chart for an absent or empty graph', () => {
    expect(buildSpendFlowChart(undefined)).toEqual({ nodes: [], links: [], totalUsd: 0 })
    expect(buildSpendFlowChart({ nodes: [], links: [] })).toEqual({
      nodes: [],
      links: [],
      totalUsd: 0,
    })
  })

  it('sets filterKey/filterValue for a normal model node', () => {
    const chart = buildSpendFlowChart(graph)
    const model = chart.nodes.find((n) => n.id === 'model:claude-sonnet-4-5')
    expect(model?.filterKey).toBe('model')
    expect(model?.filterValue).toBe('claude-sonnet-4-5')
  })
})

describe('buildSpendFlowChart -- label content', () => {
  it('strips the constant host off a repo label but keeps a #PR suffix', () => {
    const graph: SpendFlowGraph = {
      nodes: [
        {
          id: 'repo:github.com/acme/checkout#42',
          kind: 'repo',
          label: 'github.com/acme/checkout#42',
          cost_usd_micros: 1_000_000,
        },
      ],
      links: [],
    }
    const chart = buildSpendFlowChart(graph)
    expect(chart.nodes[0]?.label).toBe('acme/checkout#42 · $1.00')
  })

  it('leaves a hostless local repo key (rootcommit:<sha>) alone', () => {
    const graph: SpendFlowGraph = {
      nodes: [
        {
          id: 'repo:rootcommit:abc123',
          kind: 'repo',
          label: 'rootcommit:abc123',
          cost_usd_micros: 1_000_000,
        },
      ],
      links: [],
    }
    const chart = buildSpendFlowChart(graph)
    expect(chart.nodes[0]?.label).toBe('rootcommit:abc123 · $1.00')
  })

  it('renders a model label through shortModel, not the raw sku', () => {
    const graph: SpendFlowGraph = {
      nodes: [
        {
          id: 'model:anthropic.claude-sonnet-4-6-v1:0',
          kind: 'model',
          label: 'anthropic.claude-sonnet-4-6-v1:0',
          cost_usd_micros: 1_000_000,
        },
      ],
      links: [],
    }
    const chart = buildSpendFlowChart(graph)
    // shortModel keeps the Bedrock marker so this never collides with the
    // Anthropic-billed twin of the same model (series.spec.ts covers that in
    // full; this only proves the Sankey label actually routes through it).
    expect(chart.nodes[0]?.label).toBe('sonnet-4-6 · Bedrock · $1.00')
  })

  it('never touches a developer or service label', () => {
    const graph: SpendFlowGraph = {
      nodes: [
        { id: 'developer:dev-1', kind: 'developer', label: 'dev-1', cost_usd_micros: 1_000_000 },
        {
          id: 'service:invoice-bot',
          kind: 'service',
          label: 'invoice-bot',
          cost_usd_micros: 1_000_000,
        },
      ],
      links: [],
    }
    const chart = buildSpendFlowChart(graph)
    expect(chart.nodes.find((n) => n.kind === 'developer')?.label).toBe('dev-1 · $1.00')
    expect(chart.nodes.find((n) => n.kind === 'service')?.label).toBe('invoice-bot · $1.00')
  })
})

describe('buildSpendFlowChart -- materiality fold', () => {
  /* Model side: A $95 (95%), B $4 (4%, kept -- above the 2% floor), C $1 (1%,
   * folded). Repo side mirrors the same split so both a source- and a
   * target-side fold are exercised by the same fixture, including a link
   * that gets remapped on both ends at once. */
  const graph: SpendFlowGraph = {
    nodes: [
      { id: 'model:a', kind: 'model', label: 'a', cost_usd_micros: 95_000_000 },
      { id: 'model:b', kind: 'model', label: 'b', cost_usd_micros: 4_000_000 },
      { id: 'model:c', kind: 'model', label: 'c', cost_usd_micros: 1_000_000 },
      { id: 'repo:x', kind: 'repo', label: 'x', cost_usd_micros: 95_000_000 },
      { id: 'repo:y', kind: 'repo', label: 'y', cost_usd_micros: 4_000_000 },
      { id: 'repo:z', kind: 'repo', label: 'z', cost_usd_micros: 1_000_000 },
    ],
    links: [
      { source: 'model:a', target: 'repo:x', cost_usd_micros: 95_000_000 },
      { source: 'model:b', target: 'repo:y', cost_usd_micros: 4_000_000 },
      { source: 'model:c', target: 'repo:z', cost_usd_micros: 1_000_000 },
    ],
  }

  it('keeps a node at or above 2% of its side, folds one below it', () => {
    const chart = buildSpendFlowChart(graph)
    const ids = chart.nodes.map((n) => n.id)
    expect(ids).toContain('model:a')
    expect(ids).toContain('model:b')
    expect(ids).not.toContain('model:c')
    expect(ids).toContain('model:__other__')
    expect(ids).not.toContain('repo:z')
    expect(ids).toContain('repo:__other__')
  })

  it('conserves the folded node’s full value in the new __other__ bucket', () => {
    const chart = buildSpendFlowChart(graph)
    const modelOther = chart.nodes.find((n) => n.id === 'model:__other__')
    const repoOther = chart.nodes.find((n) => n.id === 'repo:__other__')
    expect(modelOther?.valueUsd).toBe(1)
    expect(repoOther?.valueUsd).toBe(1)
  })

  it('remaps and re-aggregates the link on both ends, conserving total cost', () => {
    const chart = buildSpendFlowChart(graph)
    const link = chart.links.find((l) => l.source === 'model:__other__')
    expect(link).toBeDefined()
    expect(link?.target).toBe('repo:__other__')
    expect(link?.valueUsd).toBe(1)
    // 95 + 4 + 1, exactly, whether or not any node folded.
    expect(chart.totalUsd).toBeCloseTo(100, 6)
  })

  it('merges an immaterial node into an __other__ bucket the backend already created', () => {
    const withExistingOther: SpendFlowGraph = {
      nodes: [
        { id: 'model:a', kind: 'model', label: 'a', cost_usd_micros: 90_000_000 },
        // Backend's own top-8 fold, seeded before the immaterial node below.
        {
          id: 'model:__other__',
          kind: 'model',
          label: SPEND_FLOW_OTHER,
          cost_usd_micros: 9_000_000,
        },
        { id: 'model:tiny', kind: 'model', label: 'tiny', cost_usd_micros: 1_000_000 },
        { id: 'repo:x', kind: 'repo', label: 'x', cost_usd_micros: 100_000_000 },
      ],
      links: [
        { source: 'model:a', target: 'repo:x', cost_usd_micros: 90_000_000 },
        { source: 'model:__other__', target: 'repo:x', cost_usd_micros: 9_000_000 },
        { source: 'model:tiny', target: 'repo:x', cost_usd_micros: 1_000_000 },
      ],
    }

    const chart = buildSpendFlowChart(withExistingOther)
    const otherNodes = chart.nodes.filter((n) => n.id === 'model:__other__')
    // Exactly one node with this id -- not a second bucket sitting alongside
    // the backend's, however the API happened to order the rows.
    expect(otherNodes).toHaveLength(1)
    expect(otherNodes[0]?.valueUsd).toBe(10)

    const link = chart.links.find((l) => l.source === 'model:__other__')
    expect(link?.valueUsd).toBe(10)
    expect(chart.totalUsd).toBeCloseTo(100, 6)
  })

  it('never folds a reserved bucket itself, no matter how small its share', () => {
    const graph: SpendFlowGraph = {
      nodes: [
        { id: 'model:a', kind: 'model', label: 'a', cost_usd_micros: 999_000_000 },
        {
          id: 'model:__unallocated__',
          kind: 'model',
          label: SPEND_FLOW_UNALLOCATED,
          cost_usd_micros: 1_000_000,
        },
        { id: 'repo:x', kind: 'repo', label: 'x', cost_usd_micros: 1_000_000_000 },
      ],
      links: [
        { source: 'model:a', target: 'repo:x', cost_usd_micros: 999_000_000 },
        { source: 'model:__unallocated__', target: 'repo:x', cost_usd_micros: 1_000_000 },
      ],
    }
    const chart = buildSpendFlowChart(graph)
    // 0.1% of the side, but a policy bucket, not a small real value -- it
    // must never be relabelled as 'Other'.
    const unallocated = chart.nodes.find((n) => n.id === 'model:__unallocated__')
    expect(unallocated).toBeDefined()
    expect(unallocated?.label).toContain('Unallocated')
  })
})
