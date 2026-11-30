# Contributing to Tokenomics

## Before you write code

**Open an issue or discussion first** for anything non-trivial, and wait for a reply.

A pull request nobody asked for is expensive on both sides: you spend hours, and we
either merge something that does not fit the architecture or decline work you already
did. Fifteen minutes in an issue avoids both.

**Exempt from this** — send the PR directly:
- fixes under ~50 lines
- typos, broken links, documentation corrections
- test coverage for existing behaviour
- anything with a clear, reproducible bug report attached

## Agent-generated contributions

We use AI coding agents ourselves — Tokenomics exists to measure them — so this is not a ban.
It is a standard.

**You are the author of what you submit.** Not the agent. If you cannot explain why a
change is correct, why it is structured the way it is, and what it does to the failure
modes documented in [`CLAUDE.md`](CLAUDE.md), it is not ready. We will ask, and "the
agent wrote it" is not an answer.

**Do not attribute commits or PRs to an agent.** No `Co-Authored-By: Claude`, no
`Claude-Session:` trailer, no "🤖 Generated with…" line, no agent name in the title or
body. Strip these before the commit lands. A reviewer needs one accountable human per
change, and that is you.

Unreviewed bulk output — sweeping refactors, mass renames, speculative "improvements" to
code the author has not read — will be closed without detailed review. This is not about
tooling; it is about whether a human stands behind the diff.

## Licensing

Tokenomics is AGPL-3.0-only. See [`LICENSING.md`](LICENSING.md) for the Apache-2.0 carve-outs
covering the API contract and plugin interfaces.

Your first PR will get a comment from CLA Assistant asking you to accept
[`CLA.md`](CLA.md). It is a licence grant, not a copyright assignment — you keep your
copyright. It exists so the project can be offered commercially alongside the AGPL.

## Getting set up

```bash
make venv
cp .env.example .env
make up          # postgres, redis, clickhouse
make migrate
make ch-migrate
make test
```

Do not `export` `.env` into your shell (e.g. `export $(grep -v '^#' .env | xargs)`)
before running `make` targets. `.env` is read by Docker Compose for the containers it
starts, using the compose service names (`postgres`, `clickhouse`, ...); the Makefile
sets its own `localhost` defaults for everything it runs on the host (`make migrate`,
`make test`, a bare `pytest`). Exporting `.env` yourself overrides those host defaults
with the container hostnames, and `make migrate` fails on a DNS lookup for `clickhouse`
that only resolves inside the compose network. See the top of `.env.example` for detail.

`make check` runs what CI runs. Green before you open the PR, please.

## What we look for in review

Read [`CLAUDE.md`](CLAUDE.md) first — it documents the invariants. Several exist because
the obvious alternative is wrong in a way that produces no error, just quietly incorrect
numbers.

The ones that come up most:

- **Tenant scoping.** Every analytical query goes through `TenantQuery`. Every
  tenant-scoped route 404s for a foreign tenant, never 403s.
- **Attribution honesty.** Numbers carry their confidence. If a change can make a figure
  less certain, the envelope has to say so.
- **The hook cannot break a session.** `agent/hooks/cc_context.py` is stdlib-only,
  bounded on every call, and exits 0 unconditionally.
- **Comments explain why.** If a comment restates the line below it, delete it. If a
  decision has a non-obvious reason, record it.
- **Tests for the thing that would silently break.** Especially anything touching the
  attribution ladder.

## Reporting a security issue

Open an issue. For something critical, email victor@bmlabs.eu instead so it can be
patched before it is public. See [`SECURITY.md`](SECURITY.md).
