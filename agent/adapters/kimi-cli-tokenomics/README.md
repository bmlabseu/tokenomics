# Tokenomics sidecar for Kimi CLI

Line attribution via the shared shell hook, usage-based cost via a small
sidecar that reads Kimi CLI's own `wire.jsonl` session transcript -- Kimi CLI
has no OpenTelemetry export and no hook payload carrying token counts, so
there is nothing to intercept; the sidecar reads the same file the CLI
already writes.

## Install

Append the `[[hooks]]` blocks this plugin ships (see
`onboarding/agents/kimi_cli.py`, snippet `hooks-toml`) to `~/.kimi/config.toml`.
There is no separate plugin-install step: Kimi CLI has no plugin system, only
config-driven shell hooks.

## Environment

Set before running Kimi CLI:

- `TOKENOMICS_ENDPOINT` -- where usage and hook records are uploaded.
- `TOKENOMICS_TOKEN` -- this tenant's ingest key, sent as `Authorization: Bearer`.
- `TOKENOMICS_STATE_DIR` -- where the wire.jsonl read-offset and spool file live
  (defaults to `~/.claude/tokenomics`).
- `KIMI_SHARE_DIR` -- overrides where Kimi CLI (and this sidecar) look for
  `sessions/` and `config.toml` (defaults to `~/.kimi`).

## What is sent

Token counts, the resolved model and provider, and a session id -- as OTLP
logs, via `otlp/dialects/kimi_cli.py`'s allowlist. What is never sent: prompt
text, assistant text, tool arguments, or tool output -- the sidecar reads
only `type` and `token_usage` off each `wire.jsonl` line, never `user_message`,
`trace_input`, `trace_output`, or anything else a wire record can carry.
