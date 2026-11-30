# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/) once it
reaches 1.0 -- see [`docs/releasing.md`](docs/releasing.md) for what versioning
means pre-1.0.

## [Unreleased]

Everything below has landed on `main` since the initial import and has not yet
been cut as a release. Grouped by feature area, not by commit -- see `git log`
for the full history.

### Added

- **Multi-agent ingest.** OTLP receiver support for Claude Code, Codex, Cursor,
  OpenCode, Gemini CLI, Qwen Code, DeepSeek Harness (dsh), Reasonix, Goose and
  Kimi CLI, each normalised through a per-vendor dialect so onboarding an
  agent never teaches the receiver anything vendor-specific. Aider, Cline,
  Kilo Code and Amp are documented as unsupported, each for a stated reason.
- **The attribution engine.** A per-session interval timeline, an ASOF join
  that places each billed request on the branch active at that instant
  (never the branch a session started on), and an ordered rule ladder --
  commit SHA, branch and time window, file overlap -- where every rule
  declares the confidence it emits. Monthly close runs by schedule, by
  command, or by an owner's action, and the effective rule set for a given
  date is visible rather than applied silently.
- **Identity resolution.** A console screen to work the unresolved-identity
  queue and record a reporting objection without touching Django admin, plus
  GDPR self-access, data export and erasure for developers.
- **Code-host connections.** GitHub (App), GitLab (OAuth) and Bitbucket (app
  password) connect from Settings; pull requests and webhook deliveries
  arrive without a manual step per repository, and a webhook can never move
  a pull request backwards in time.
- **Connectors.** Create, probe and reconcile a connector -- Mistral,
  DeepSeek, AWS Bedrock, Google Vertex AI Agent Engine, Anthropic Claude Code
  -- over the REST API, backed by an encrypted per-tenant credential store,
  with derived cost compared against each vendor's own reported figure.
- **Production-agent spend.** Usage polled from LiteLLM lands in ClickHouse as
  its own subject, structurally separate from developer spend end to end --
  no `min_group_size` floor, no identity resolution, no repo/branch/PR
  columns -- with its own Agents screen in the SPA.
- **Organisation and access management.** Self-serve signup, invitations,
  member and role management, read-once API keys, MFA, login lockout and
  session revocation, plus team-scoped access control with a real ClickHouse
  role sweep.
- **FOCUS export.** A FOCUS 1.4 conformant dataset with `x_Tokenomics*` columns for
  pull request, commit SHA, attribution method and confidence, working with
  or without S3-compatible object storage configured.
- **Audit trail.** An append-only, tenant-scoped event for every privileged
  action, with an owner-facing log.
- **Commercial model, phase 1.** A design spike
  (`docs/commercial-model.md`) followed by `BillingPlan`,
  `BillingSubscription` and `BillingMeter`, a daily/monthly meter rollup, and
  a read-only billing API and Settings panel.
- **Operability.** Prometheus metrics for the ingest pipeline, request-id log
  correlation across receiver and writer, optional Sentry error reporting,
  and nightly Postgres/ClickHouse backups with a rehearsed, CI-verified
  restore drill.
- **Container-backed agent end-to-end tests.** Real, published vendor CLI
  binaries run in Docker and their output is replayed through the actual
  receiver -- how several wire-shape and race-condition bugs were found,
  rather than assumed away by a fake.
- The marketing site.

### Changed

- Team cost-sharing uses real per-token-type coefficients instead of a flat
  split across a session.
- ClickHouse hardened for production: a least-privilege read user, a
  documented profile, and encryption-at-rest guidance.

### Fixed

- The OTLP ingest boundary rejects an unauthenticated hook upload with 401,
  never 500; a raw ingest key is shown once and never stored in plaintext.
- The ClickHouse writer waits out an outage and dead-letters only the rows
  ClickHouse actually refuses, instead of the whole batch.
- A retracted session-to-pull-request link is tombstoned in ClickHouse, not
  only in Postgres.
- The team cost summary always accounts for the unassigned pool and honours
  `keep` on it; a k-anonymity floor bypass and a team-lead fallthrough to
  org-wide data are closed; a signup TOCTOU race and an unenforced password
  policy are fixed.
- The base `docker-compose.yml` fails closed on missing secrets and binds
  every port to loopback, rather than booting with a guessable default.

### Security

- Every SPA response carries security headers and a Content-Security-Policy;
  only the product's own login and signup are reachable, with allauth
  serving social provider callbacks alone.
