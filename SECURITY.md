# Security

## Reporting a vulnerability

**Most security issues: open an issue.** Public reports are welcome and are the fastest
route to a fix.

**Something critical: email victor@bmlabs.eu instead.** Critical means a working attack
against a running deployment that we would want patched before it is public — the
classes listed below, or anything else that exposes one organisation's data to another,
grants access without valid credentials, or leaks source or prompt content.

Either way, include what you found, how to reproduce it, and what an attacker could do
with it. We will acknowledge within three working days and keep you updated until it is
resolved. If you would like credit in the release notes, say so.

## What counts as critical

Tokenomics is multi-tenant and holds engineering-organisation data, so the sharp edges are:

- **Cross-tenant data access.** Any path that returns one organisation's data to another
  is our most severe class of bug. The isolation model is documented in
  [`CLAUDE.md`](CLAUDE.md) and swept by `backend/tests/test_tenant_isolation.py`.
- **Ingest key forgery or escalation.** Ingest keys live on every developer laptop in a
  customer's organisation and are append-only by design. Any way to read data with one,
  or to write into another tenant, is critical.
- **Tenant identity taken from client input.** `OTEL_RESOURCE_ATTRIBUTES` is
  developer-editable and is never an authorisation boundary. A path where it becomes one
  is critical.
- **Privacy-policy bypass.** Reading individual-level data from a tenant configured for
  team-only reporting, including by differencing aggregates.

## What we deliberately do not collect

Tokenomics stores structural telemetry: counts, durations, model names, token counts, and git
metadata (repository, branch, commit SHA, file paths). It does **not** store prompts,
assistant responses, tool arguments, shell commands, or file contents.

This is enforced in two places: the content-capture environment variables are left unset
in the managed configuration we ship, and the OTLP decoder strips those attributes again
at the boundary in case a developer enabled them locally.

We do not use Anthropic's Compliance API, which exposes session transcripts.

If you find a path where prompt or source content reaches storage or logs, treat it as a
vulnerability and report it here.

## Supported versions

The latest minor release receives security fixes. Tokenomics is pre-1.0; there are no
long-term support branches yet.
