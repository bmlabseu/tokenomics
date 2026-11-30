<div align="center">

# Tokenomics

**The FinOps cockpit for AI agent spend.**

Every coding agent, model provider and production agent your company pays for, in one
place, attributed to the teams, developers, repositories and pull requests behind it.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)

</div>

![The Tokenomics overview: total spend, spend over time by model, and the share not attributed to a pull request](docs/assets/overview.png)

## What it does

- **See all agent spend in one place.** Developer agents (Claude Code, Codex, Cursor,
  Copilot, Gemini CLI and more), provider accounts (Anthropic, AWS Bedrock, Google Vertex,
  Mistral, DeepSeek) and production agents behind LiteLLM, on one bill.
- **Break it down any way finance asks.** By team, developer, repository, model, agent and
  over time, with a spend-flow view of where the money went.
- **Tie cost to shipped work.** Each request is placed on the pull request it helped
  produce, with a confidence grade on every figure (exact, branch-inferred, unattributed).
  Unattributed spend is shown, never hidden.
- **One price, every vendor.** Cost is computed from a single dated price book, so tools
  that report no cost (or their own estimate) are priced the same way, and reconciled
  against the vendor's own figures.
- **Get value from seats.** Compare subscription seats with what the same usage would cost
  at API rates, and spot seats that go unused.
- **Act on it.** Recommendations for idle seats, cost outliers, model mix, cache bloat and
  context-heavy sessions, and whether the ones you acted on saved money.
- **Plug into your FinOps stack.** FOCUS 1.4 export (with pull request columns), a read API,
  and an MCP server so an agent can answer "what did this repo cost this month?".
- **Private by design.** No prompts, completions or code are collected. Reporting can be
  limited to team level with a minimum group size, enforced in the database. Self-host it
  or use the managed cloud.

## Supported

| | |
|---|---|
| **Coding agents** | Claude Code, Codex, Cursor, GitHub Copilot, Gemini CLI, Qwen Code, OpenCode, Goose, Kimi CLI, Reasonix, DeepSeek Harness |
| **Provider connectors** | Anthropic (Claude Code admin), AWS Bedrock, Google Vertex AI, Mistral, DeepSeek |
| **Production agents** | Any service routed through LiteLLM |
| **Code hosts** | GitHub, GitLab, Bitbucket |
| **Export** | FOCUS 1.4 (CSV or Parquet), REST API, MCP |

## Quick start

```bash
git clone https://github.com/bmlabseu/tokenomics && cd tokenomics
make venv
make stack   # API on :8000, dashboard on :8080
make demo    # seed a demo organisation: owner@acme.dev / tokenomics-demo
```

Then open <http://localhost:8080>. To send your own Claude Code usage to it, run
`make claude` and restart Claude Code.

For a production deployment (Docker Compose on a VM, TLS, backups, upgrades) see
[`docs/deployment.md`](docs/deployment.md).

## How it works

```
Coding agents ---OTLP---+
Git-context hook -------+--> API --> Redis --> ClickHouse (facts) --> dashboard, API, FOCUS
Provider connectors ----+                          ^
Code hosts --webhooks--> worker --> Postgres (configuration) ---+
```

A small hook on each developer machine records which repository and branch a session was
on. Each billed request is then placed on the branch that was active at that moment and
matched to its pull request. Stack: Django, Postgres, Redis, ClickHouse and a Vue
dashboard.

## Documentation

- [Deployment](docs/deployment.md) and [operations](docs/operations.md)
- [Connecting code hosts](docs/code-hosts.md)
- [MCP server](docs/mcp.md)
- [Adding an agent](docs/adding-an-agent.md)
- [Developer and production agents](docs/subject-model.md)

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). [`CLAUDE.md`](CLAUDE.md) lists the invariants
the code relies on.

## Licence

AGPL-3.0. The API contract, generated client and plugin interfaces are Apache-2.0, see
[`LICENSING.md`](LICENSING.md).
