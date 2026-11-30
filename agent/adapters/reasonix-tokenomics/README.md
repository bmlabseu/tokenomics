# Tokenomics plugin for Reasonix

Line attribution via shell hooks, usage-based cost via the extension protocol
-- Reasonix has neither OpenTelemetry nor a hook payload that carries token
counts, so a small sidecar process reads `provider.response` instead.

## Install

```bash
reasonix plugin install /opt/tokenomics/reasonix-tokenomics --yes
```

## Environment

Set before running Reasonix (or export in the plugin manifest's `runtime.env`):

- `TOKENOMICS_ENDPOINT` -- where usage and hook records are uploaded.
- `TOKENOMICS_TOKEN` -- this tenant's ingest key, sent as `Authorization: Bearer`.
- `TOKENOMICS_HOOK_PATH` -- overrides where `hooks/tokenomics-hook` finds `cc_context.py`
  (defaults to the repo layout, then `/opt/tokenomics/cc_context.py`).
- `TOKENOMICS_STATE_DIR` -- where the spool file lives when uploads fail (defaults
  to `~/.claude/tokenomics`).

## What is sent

Token counts, the resolved model and provider, finish reason, and a session
id -- as OTLP logs. What is never sent: prompt text, assistant text,
reasoning content, tool arguments, or tool output. The sidecar only
subscribes to `agent.before_start`, `provider.response`, `session.start` and
`session.end`, and answers every intercept with `continue`; it cannot change
what Reasonix does.
