# @tokenomics/api

A typed TypeScript client for the [Tokenomics](https://github.com/tokenomics-org/tokenomics) API,
generated from [`schema.yaml`](../../schema.yaml). Licensed Apache-2.0 — see
[`LICENSING.md`](../../LICENSING.md) for why this package, and a handful of
other interface files, carry a different license than the rest of the
(AGPL-3.0) repository.

## Install

```bash
npm install @tokenomics/api
```

## Usage

Reading requires a **read API key** (`al_read_...`), minted from
`Settings -> API keys` in the Tokenomics dashboard. Never use an ingest key here —
`readApiKey` and `ingestKey` are separate credential namespaces so a leaked
dashboard key can never be used to forge telemetry.

```ts
import { TokenomicsClient } from "@tokenomics/api";

const client = new TokenomicsClient({
  baseUrl: "https://app.example.com",
  apiKey: process.env.TOKENOMICS_READ_API_KEY!,
});

// List sessions for an organisation, newest-ended first.
const { sessions, suppressed } = await client.get("/api/v1/orgs/{tenant_slug}/sessions", {
  path: { tenant_slug: "acme" },
});
if (!suppressed) {
  for (const session of sessions) {
    // Every numeric field ships in a {value, unit, attribution, estimated,
    // suppressed} envelope (CLAUDE.md invariant 6) -- there is no bare
    // number to read, because an unmarked one is a claim we cannot back.
    console.log(session.session_id, session.tool, session.cost_usd_derived_micros.value);
  }

  // Read the full per-session panel: turns, steps, timing, tokens, timeline.
  const panel = await client.get("/api/v1/orgs/{tenant_slug}/sessions/{session_id}", {
    path: { tenant_slug: "acme", session_id: sessions[0].session_id },
  });
  console.log(panel.tokens, panel.timeline);
}
```

`client.get`/`post`/`delete` are generic over every path `schema.yaml`
defines: the path string you pass selects the response type, the query type
and (for `post`) the body type automatically, straight from the generated
`paths` interface in `src/schema.gen.ts` — there is no per-endpoint method to
keep in sync by hand.

A failed request throws `TokenomicsApiError`, which carries the HTTP status and the
`X-Request-ID` the server echoed back — quote that id if you report a problem,
the same way the dashboard's own error toasts do (`docs/operations.md`).

## Development

This package has exactly two dependencies, both dev-only: `openapi-typescript`
(generates `src/schema.gen.ts` from `schema.yaml` — that generation is the
entire reason this package exists) and `typescript` (compiles the hand-written
client against those generated types). Nothing ships to `dependencies`: the
published package is plain fetch-based JavaScript with no runtime library of
its own to pull in.

```bash
pnpm install
pnpm run generate   # regenerate src/schema.gen.ts from ../../schema.yaml
pnpm run typecheck  # tsc --noEmit
pnpm run build      # emit dist/
```

CI's `api-client` job runs `generate` and fails the build on any diff, so
`src/schema.gen.ts` never drifts from `schema.yaml` silently — see
`.github/workflows/ci.yml`.
