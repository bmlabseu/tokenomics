# MCP server: spend data inside a coding agent's own session

`agent/mcp/tokenomics_mcp.py` is a single-file, stdlib-only stdio MCP server. A developer
registers it with their coding agent so the agent itself can answer questions like
"what has this repo cost this month" or "are there any open cost recommendations for
this org" without anyone leaving the session to open the dashboard.

It is a thin, read-only HTTP client of Tokenomics's own analytics API (`backend/analytics/`,
`backend/recommendations/`) — it never talks to Postgres or ClickHouse directly, and it
holds no privileged credential: it authenticates with a **read API key**
(`accounts.models.ReadApiKey`, `al_read_...`), the same credential type a BI tool like
Metabase would use, issued by an organisation owner or admin from *Settings → API
keys*.

## What it exposes

Two tools:

| Tool | Args | What it calls |
|---|---|---|
| `get_usage` | `start?`, `end?` (ISO dates), `group_by?` (`model` \| `repo` \| `developer`), `include_identities?` | `overview` (no `group_by`), `cost-over-time` (`model`), `repositories` (`repo`), or `developers` (`developer`) |
| `get_recommendations` | `include_identities?` | `recommendations/` — open, non-dismissed findings with a measured/estimated summary |

Both return the response envelope **untouched** — `{value, unit, attribution,
estimated, suppressed}` on every numeric field (CLAUDE.md invariant 6). If a figure
comes back `suppressed: true`, that means the organisation's privacy policy — or, as
below, this credential's own role — withholds it; it is not zero, and the tool does not
paper over that distinction.

### Why `get_usage`'s `group_by` doesn't call `cost-over-time` for everything

`analytics.queries.cost_over_time`'s real `group_by` vocabulary is `model`, `tool`,
`team` and `none` — it has no `repo` or `developer` axis. Rather than force the MCP
tool's three group-bys onto an endpoint that only supports one of them, `group_by=repo`
and `group_by=developer` are routed to the dedicated `repositories` and `developers`
list endpoints instead, which is what those questions actually mean on the dashboard
too. Omitting `group_by` calls `overview`, the same headline the SPA's front page shows.

## What a read API key can actually reach

A read key authenticates as `ReadApiKeyPrincipal`, which `analytics.views.TenantScopedView`
resolves to **`Role.BILLING`** — deliberately "the least resolving power any membership
could have" (see `accounts/authentication.py` and `analytics/views.py`'s
`TenantScopedView.window`). `Role.BILLING` is **not** in
`accounts.models.INDIVIDUAL_VISIBILITY_ROLES` (`{OWNER, ADMIN, TEAM_LEAD}`), and a read
key has no login behind it to satisfy the GDPR self-access carve-out either. The
practical consequence:

- **`group_by=developer`** (`GET /developers`) will always come back
  `{"granularity": "team_only", "results": [], "suppressed": true, "reason":
  "individual_reporting_disabled", ...}` for a read-key caller — regardless of the
  organisation's own `DataPolicy.reporting_granularity` setting. This is not a bug in
  this integration; it is the product correctly treating an unattended, long-lived
  credential as less trusted than any human membership. `get_usage` relays that
  envelope untouched, same as any other suppressed figure.
- **`group_by=repo`** (`GET /repositories`) still returns real repo-level totals
  (`repo_key`, `cost`, `sessions`, ...) — repository attribution is not personal data
  (`docs/subject-model.md`) — but the per-row `developers` contributor list inside each
  repo comes back empty for the same reason as above.
- **`get_recommendations`** works fully: `RecommendationListView` uses the same
  `[HasTenantAccess, CanReadAnalytics]` pair as every other analytics view, and
  `Recommendation.SubjectKind` (`org`, `team`, `repo`, `model`, `seat`) has no
  `developer` member at all, so nothing here was ever individual-scoped in the first
  place.

If you need per-developer numbers from an automation, that has to be a human's session
cookie, not a read key — by design.

## Pseudonymisation (on by default)

Every `user_email` / `developer_id` pair a response carries (`DeveloperListView`'s and
`RepositoryListView`'s rows) is replaced with a stable `dev-<hash6>` pseudonym before
the tool result is returned, and the matching `avatar_url` — a face photo identifies
exactly as much as the email it came from — is blanked. Pass `include_identities: true`
on either tool to get real emails and ids back (useful when you, a human, are asking
your own agent to look something up on your own behalf and already have dashboard
access to the same data).

Pseudonyms are derived from `sha256(salt : org : identity)`, truncated to 6 hex
characters. The salt is minted on first use and cached at
`$TOKENOMICS_STATE_DIR/mcp-salt` (default `~/.claude/tokenomics/mcp-salt`, the same state directory
`agent/hooks/cc_context.py` already uses), `chmod 600`, so the same developer resolves
to the same pseudonym across calls in one session and across restarts of the server —
but a different organisation's read key on the same machine cannot correlate a
pseudonym against this one, because the org slug is mixed into the hash.

**Repository names are never pseudonymised.** This is a deliberate divergence from the
CodeBurn stdio MCP server this was ported the idea from (see LICENSING.md's CodeBurn
section): CodeBurn pseudonymises *project* names because its data is entirely local to
one person's machine, so a project name is the only thing that could identify someone
else. Tokenomics's data spans a whole organisation, and the axis that needs pseudonymising is
the opposite one — an agent asking "what has *this* repo cost" needs the real repo name
back, or the answer is useless, and a repository is not personal data in the first
place (`docs/subject-model.md`).

## Registering it

### Claude Code

```bash
claude mcp add tokenomics \
  -e TOKENOMICS_READ_KEY=al_read_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx \
  -e TOKENOMICS_ENDPOINT=https://tokenomics.example.com \
  -e TOKENOMICS_ORG=acme \
  -- python3 /path/to/claude-otel/agent/mcp/tokenomics_mcp.py
```

Add `--scope project` to check the registration into a repo's own `.mcp.json` for a
team (omit the key there and let each developer supply their own via a local `.env` —
never commit a read key), or leave the default `local` scope for a personal, per-machine
registration.

### Generic MCP client (config JSON)

Any client that reads the common `mcpServers` config shape:

```json
{
  "mcpServers": {
    "tokenomics": {
      "command": "python3",
      "args": ["/path/to/claude-otel/agent/mcp/tokenomics_mcp.py"],
      "env": {
        "TOKENOMICS_READ_KEY": "al_read_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "TOKENOMICS_ENDPOINT": "https://tokenomics.example.com",
        "TOKENOMICS_ORG": "acme"
      }
    }
  }
}
```

### Env vars

| Var | Required | What |
|---|---|---|
| `TOKENOMICS_READ_KEY` | For tool calls | The raw `al_read_...` key from *Settings → API keys*. `tools/list` works without it — only an actual `tools/call` needs credentials — so a client can discover the tools before a key is configured. |
| `TOKENOMICS_ENDPOINT` | For tool calls | Tokenomics's base URL, e.g. `https://tokenomics.example.com`. No trailing path. |
| `TOKENOMICS_ORG` | For tool calls | The tenant slug — the same `<slug>` that appears in `/api/v1/orgs/<slug>/...` and in the dashboard's own URL. |
| `TOKENOMICS_STATE_DIR` | No | Where the pseudonymisation salt is cached. Defaults to `~/.claude/tokenomics`. |

A missing var never crashes the server: `tools/call` returns a normal MCP tool result
with `isError: true` and a message naming exactly which var is missing.

## Protocol notes

Minimal MCP over stdio: JSON-RPC 2.0, **newline-delimited JSON** (one message per
line, both directions — MCP stdio does not use LSP-style `Content-Length` framing).
`initialize` declares `protocolVersion: "2025-06-18"` and `capabilities.tools`;
`notifications/initialized` is accepted and produces no reply; `tools/list` and
`tools/call` are implemented; anything else gets a JSON-RPC `-32601 Method not found`.
A malformed line never brings the process down — it is logged to stderr and answered
with a `-32700 Parse error`, and the very next well-formed line is served normally.
The process exits `0` on stdin EOF.

## Testing

`backend/tests/test_mcp_server.py` drives the script as a real subprocess over stdio
pipes against a small stdlib `HTTPServer` standing in for Tokenomics's API — no Django, no
database, no ClickHouse; the script under test is a standalone stdlib client of an
HTTP API and nothing here depends on the analytics query layer itself (that is already
covered by `test_analytics_clickhouse.py`, `test_role_sweep.py` and
`test_read_api_keys.py`).
