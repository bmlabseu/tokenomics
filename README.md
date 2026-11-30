<div align="center">

# Tokenomics

**What did that pull request actually cost?**

Per-developer, per-repository and per-pull-request attribution of AI coding agent spend.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)

</div>

---

Your Claude Code bill went from $8k to $140k and nobody can tell you whether it was
worth it. Anthropic's own analytics will tell you a pull request was AI-assisted. Your
cloud cost tool will tell you the org spent $140k. **Nothing joins the two.**

A token count arrives attached to a request id. A merged pull request arrives attached
to a commit. No field in either one points at the other.

Tokenomics reconstructs that join, and tells you how confident it is.

```
PR #4821  Add rate limiting to ingest          $284.12   |||  Exact
          acme/api . 3 sessions . 2 developers

PR #4830  Refactor the session timeline       ~$412.08   ||.  Branch-inferred
          acme/api . 7 sessions . 1 developer

          $1,842 of $12,847 (14.3%) could not be attributed to a PR
```

## Why this is hard, and why nobody else does it

Claude Code stamps `session.id` on every signal it emits and knows **nothing** about
git -- no repository, no branch, no pull request. The closest thing it carries is a local
filesystem path.

So the join has to be reconstructed on the developer's machine, and then made honest:

1. A hook resolves repo, branch and HEAD on each session event, keyed to the same
   `session.id` the telemetry carries.
2. The backend builds a **timeline of intervals** per session -- not one row per session.
   Developers switch branches mid-session, work across monorepos and use worktrees;
   attributing a whole session to the branch it started on is the easiest way to produce
   per-PR numbers that look right and are wrong.
3. Each billed request is placed on the branch that was active *at that instant*, with a
   ClickHouse `ASOF JOIN`.
4. Branch maps to PR through an ordered, first-match rule ladder -- commit SHA (exact),
   branch and time window (the workhorse), file overlap (weak) -- where **each rule
   declares the confidence it emits**.

Every number carries that grade. `~$412.08` with a dotted underline is not the same
claim as `$284.12`, and the UI says so.

## What makes it different

**Measured, not allocated.** Other tools divide a daily per-developer total and spread it
proportionally. Tokenomics measures the sessions that actually produced the branch, and shows
you which ones.

**Coverage is always in frame.** A per-PR breakdown covering 60% of spend is misleading
unless the other 40% is visible next to it. The unattributed bucket is a row, never a
null.

**Cost is derived, not trusted.** Claude Code's own `cost_usd` is a client-side estimate
from a price table baked into the binary, and most other agents emit no cost at all. Tokenomics
computes cost from its own dated, multi-source price book and keeps the vendor's figure
only for reconciliation.

**It never sees your code.** No prompts, no completions, no tool arguments, no file
contents. The content-capture flags are left off *and* stripped again at the ingest
boundary in case a developer turned them on locally. Structural telemetry gives every
number on the dashboard.

**Privacy is a query-layer control, not a UI toggle.** Reporting granularity and a minimum
group size are enforced in SQL, so a tenant configured for team-level reporting is not one
API call away from individual data. That is what makes the works-council conversation
winnable in the EU.

## Quick start

Installing from a release (`ghcr.io/bmlabseu/tokenomics` + `docker-compose.release.yml`,
see [`docs/releasing.md`](docs/releasing.md)): no release has been published yet --
until then, build from source below.

```bash
git clone https://github.com/bmlabseu/tokenomics && cd tokenomics
make venv

make stack       # everything in docker: API :8000, SPA :8080, writer, worker, beat
make demo        # seed a demo tenant so the dashboard has something to show
```

`make stack` applies `docker-compose.dev.yml`, which caps every service, trims
ClickHouse from server defaults to laptop ones, and supplies the throwaway
`DJANGO_SECRET_KEY`/`POSTGRES_PASSWORD`/`CLICKHOUSE_PASSWORD` the base compose file
now requires. The whole stack idles around 900 MB against a 3 GB ceiling. `make ps`
shows the live figures.

Prefer autoreload? `make dev` runs only the datastores in docker and the API on the
host. `make down` stops; `make nuke` also deletes the volumes.

### Deploying on a VM

A bare `docker compose up -d` (no overlay) is the supported path for a real
deployment -- README's own claim above ("Docker Compose on a VM is a supported
deployment, not a fallback") only holds because the base `docker-compose.yml`
refuses to guess at security-relevant defaults. It runs `config.settings.prod`,
binds the API and SPA to `127.0.0.1` (put a TLS terminator in front of `frontend`),
and won't start until you set real values for `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`
and `CLICKHOUSE_PASSWORD` -- in `.env` (copy `.env.example`) or the environment.
Generate the secret key with `python -c "import secrets; print(secrets.token_urlsafe(50))"`.

**Rotate.** If a deployment ever ran with an earlier committed default `SECRET_KEY`,
generate a new one and change the Postgres and ClickHouse passwords. Rotating the
secret key invalidates every existing session and any pending invitation link.

### Point your own Claude Code at it

```bash
make claude
```

That mints a local ingest key, then merges the telemetry `env` block and the
git-context hooks into your `~/.claude/settings.json` -- the same configuration the
onboarding page generates for a real tenant, aimed at localhost. It merges rather than
overwrites, backs the file up first, and reuses the key already installed so re-running
does not revoke one a running session is still using.

Restart Claude Code afterwards and accept the two approval prompts (endpoint and hooks);
rejecting either exits Claude Code rather than continuing without telemetry. Then work
normally and watch your own sessions land on <http://localhost:8080>.

`make claude-status` shows what is configured, `make claude-rotate` forces a new key, and
`make claude-off` removes everything it added.

For a real deployment the setup page generates the same configuration with the tenant's
ingest key already substituted, one tab per agent.

## Architecture

```
Claude Code CLI ---OTLP---+
                          +--> Django (async receiver) --> Redis Streams --> ClickHouse
git-context hook ---------+                                                      ^
                                                                                 |
GitHub / GitLab / Bitbucket --webhooks--> Celery --> Postgres (control plane) ---+
```

Three dependencies: **Postgres, Redis, ClickHouse.** S3-compatible object storage is
optional: FOCUS export works without it, streaming the file straight to the caller
instead of a bucket, and upgrades to an uploaded object the moment one is configured.
Four processes: `web`,
`otlp_writer`, `worker`, `beat`. No orchestrator required -- Docker Compose on a VM is a
supported deployment, not a fallback; [`docs/deployment.md`](docs/deployment.md) covers
TLS termination, minimum production env, first start, upgrade order and backups.

Telemetry is terminated in the application itself rather than by a collector, so auth,
tenancy and quota are one decision in one process, the ClickHouse schema is ours, and
redaction happens per record.

| | |
|---|---|
| `agent/` | What runs on developer machines -- a zero-dependency hook that never breaks a session |
| `backend/otlp/` | OTLP/HTTP receiver, per-tenant quota, Redis buffer, batched ClickHouse writer |
| `backend/attribution/` | The rule engine, versioning, effective dating, immutable monthly close |
| `backend/identity/` | Account / User / UserAccount spine with date-ranged team enrollment |
| `backend/focus/` | FOCUS 1.4 conformant export, so your existing FinOps tool can ingest it |
| `web/` | Vue 3 dashboard |

## FOCUS export

Tokenomics emits a [FOCUS](https://focus.finops.org) 1.4 conformant dataset with `x_Tokenomics*`
columns for pull request, commit SHA, attribution method and confidence. Your existing
FinOps tool has no idea what a pull request is; this hands it the column.

Object storage (`FOCUS_S3_*`) is optional. Configured, an export uploads and hands back
the object's location; unconfigured, the same export streams the CSV or Parquet file
straight back to the caller instead. `docker compose up` with the dev overlay
(`docker-compose.dev.yml`) wires a MinIO container so the upload path works out of the
box on a laptop too.

## Status

Pre-1.0 and moving fast. Three lists, because "built" and "works from the product" are
different claims and conflating them is how a demo promises something a customer cannot
click on.

### Works end to end

- **Multi-agent ingest.** The OTLP receiver decodes Codex, Cursor, OpenCode, Copilot, Gemini
  CLI, Qwen Code, DeepSeek Harness (dsh), Reasonix and Kimi CLI alongside Claude Code, and a fact lands
  per agent rather than being dropped at the fact boundary
  (`clickhouse/migrations/0019_facts_are_not_claude_only.sql`). Vendors that do not export our
  own OTLP shape natively are normalised by a per-vendor dialect (`backend/otlp/dialects/`)
  before the rest of the receiver sees them, so a dialect can add a tool without teaching the
  decoder anything vendor-specific. Aider, Cline, Kilo Code and Amp are onboarded as
  documented-unsupported rather than silently missing — each for a different, specific reason
  (see `backend/onboarding/agents/`).
- **Goose lands with cost, not just attribution.** Its usage rides on OTLP trace spans, so
  the receiver decodes spans through the same per-vendor dialect seam as logs
  (`backend/otlp/dialects/goose.py`), and the container end-to-end test asserts the derived
  cost against the price book (`backend/tests/agent_e2e/test_goose_container.py`).
- **Kimi CLI gets both**, via a sidecar that reads the `wire.jsonl` transcript it already
  writes per session rather than intercepting anything — see
  `agent/adapters/kimi-cli-tokenomics/`. Running the real hook engine in a container test found (and
  fixed) a genuine spool/flush race in the shared hook itself, not just a Kimi-specific bug —
  see `backend/tests/test_hook_spool_flush.py`.
- **The hook, the interval timeline and the attribution ladder.** Including the
  branch-switch-mid-session case — cost is placed on the session timeline by an ASOF join,
  never on the session as a whole.
- **Identity resolution**, with a console screen to work the unresolved queue and record a
  reporting objection without touching Django admin.
- **Connectors.** Create, probe and reconcile a connector — Mistral, DeepSeek, AWS Bedrock,
  Google Vertex AI Agent Engine, Anthropic Claude Code — over the REST API, with an encrypted
  per-tenant credential store (`ConnectorConnection`) and comparison of derived cost against
  the vendor's own figure, grouped by provider (`backend/connectors/reconcile.py`). The SPA
  screens read all of this; nothing here says "not wired up" anymore.
- **Code-host connections.** An organisation connects GitHub (App), GitLab (OAuth) or
  Bitbucket (app password) from Settings, and pull requests and webhook deliveries start
  arriving without a manual step per repository — see [`docs/code-hosts.md`](docs/code-hosts.md).
- **Member management.** Owners manage members, roles and invitations, and read (never see
  again) API keys, in the product; self-serve signup and invitation acceptance both exist in
  the SPA.
- **Monthly close.** A period closes by schedule, by command, or by an owner's action; the
  attribution rule set in force for a given date is visible, not just applied silently.
- **Audit trail.** Every privileged action leaves an append-only, tenant-scoped event, with an
  owner-facing log.
- **Operability.** Prometheus metrics for the ingest pipeline, request-id log correlation,
  optional Sentry error reporting, and nightly Postgres/ClickHouse backups with a rehearsed
  restore drill — see [`docs/operations.md`](docs/operations.md).
- **GDPR self-access.** A login account linked to its measured developer can read its own data
  even under a team-only policy.
- **Deterministic dedup.** `event_uid` is stamped ingest-time from stable fields, so a replayed
  batch deduplicates instead of double-counting (`clickhouse/migrations/0020_event_uid_is_writer_owned.sql`).
- **Container-backed agent end-to-end tests.** `backend/tests/agent_e2e/` (marker
  `agent_container`) runs the real Claude Code, Codex, Gemini CLI, dsh, Reasonix, Goose and
  Kimi CLI binaries in Docker and replays their output through the actual receiver, rather
  than a fake of any of them — this is how the Claude Code and Codex event-name dialect bugs,
  the Gemini CLI token-attribute mismatch, Goose's trace-not-log cost signal, and a real
  spool/flush race in the shared hook (surfaced by Kimi CLI's parallel hook dispatch) were
  found, not assumed away. Run with Docker available; CI runs them in a dedicated job.
- **FOCUS export**, with or without S3-compatible object storage configured — unconfigured,
  the export streams straight back to the caller instead of a bucket; see
  [`docs/deployment.md`](docs/deployment.md).
- **Production-agent spend via LiteLLM.** Polled into Postgres (`connectors.litellm`), mirrored
  into ClickHouse as the agent subject (`subject_type='agent'` on `fact_api_request`, its own
  `agg_agent_daily` rollup) and served at `GET /api/v1/orgs/{slug}/agents`, with a Agents screen
  in the SPA. Kept structurally separate from person-side spend end to end — no
  `min_group_size` floor, no identity resolution, no repo/branch/PR columns — because the two
  subjects share almost nothing; see [`docs/subject-model.md`](docs/subject-model.md).

### Not built

- **Billing, plans and seats.** [`docs/commercial-model.md`](docs/commercial-model.md) is a
  design spike (vocabulary, seat definition, payment boundary) with no implementation yet.
- **Outbound alerts and digests.** Metrics exist to scrape and alert on
  (`docs/operations.md`); the product does not yet push a notification itself.

See [`docs/subject-model.md`](docs/subject-model.md) for why developer agents and
production agents are deliberately modelled as different subjects,
[`docs/adding-an-agent.md`](docs/adding-an-agent.md) for the checklist to follow when
onboarding the next CLI agent, [`docs/deployment.md`](docs/deployment.md) for running
this in production, [`docs/operations.md`](docs/operations.md) for backups and metrics,
[`docs/code-hosts.md`](docs/code-hosts.md) for connecting GitHub, GitLab or Bitbucket,
and [`docs/commercial-model.md`](docs/commercial-model.md) for the (unbuilt) design of
plans and seats.

## Contributing

Read [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`CLAUDE.md`](CLAUDE.md) -- the latter
documents the invariants, several of which exist because the obvious alternative is wrong
in a way that produces no error, just quietly incorrect numbers.

We use AI coding agents ourselves. We do not attribute commits to them: **you** are the
author of what you submit.

## Licence

AGPL-3.0-only. The API contract, generated client and plugin interfaces are Apache-2.0 so
that integrating with Tokenomics never raises a copyleft question -- see
[`LICENSING.md`](LICENSING.md).

The measurement engine stays open, deliberately. Trust in the number is the entire point
of the product, so the part you are entitled to doubt is the part you can read.
