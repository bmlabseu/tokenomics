"""Gemini CLI's token-count attributes are not spelled the way `enrich.py` expects.

Found empirically, not assumed: `docs/adding-an-agent.md` and `enrich.py`
treat Gemini CLI as "native, our shape" needing no dialect -- its event names
genuinely are prefixed (`gemini_cli.api_response`, confirmed against the real,
pinned CLI in `backend/tests/agent_e2e/test_gemini_cli_container.py`), but
its usage attributes are `input_token_count`/`output_token_count`/
`cached_content_token_count`/`thoughts_token_count`, not the canonical
`input_tokens`/`output_tokens`/`cache_read_tokens`/`reasoning_tokens`
`enrich.TOKEN_ATTRIBUTES` reads unconditionally for every tool -- so every
real session priced to zero tokens despite fact rows landing at all. Renamed
here, the same way `otlp/dialects/codex.py` renames Codex's `*_token_count`
attributes.

Gemini's "thinking" tokens are billed as part of `output_token_count`, not on
top of it (the Gemini API's own usage accounting), so
`reasoning_billed_in_output` is set to keep pricing from double-counting --
the same reasoning DeepSeek and Codex both need.

This also closes a real content-leak an older Gemini CLI release exposed and
this dialect's allowlist keeps closed regardless of version: a `response_text`
attribute on `gemini_cli.api_response` that carried the full raw HTTP
response body (candidates, parts, text) of the model's routing-classifier
side call, independently of `telemetry.logPrompts`. Neither it nor `prompt`
is on this dialect's allowlist.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

SCOPE_PREFIX = "gemini-cli"
EVENT_PREFIX = "gemini_cli."

_TOKEN_RENAME = {
    "input_token_count": "input_tokens",
    "output_token_count": "output_tokens",
    "cached_content_token_count": "cache_read_tokens",
    "thoughts_token_count": "reasoning_tokens",
}

ALLOWED_ATTRIBUTES = frozenset(
    {
        "session.id",
        "prompt_id",
        "model",
        "duration_ms",
        "status_code",
        "auth_type",
        "tool_name",
        "success",
        "decision",
        "hook_name",
        "hook_type",
        "prompt_length",
    }
)


class GeminiCliDialect:
    tool = "gemini_cli"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return scope_name.startswith(SCOPE_PREFIX)

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = attributes.get("event.name")
        if not name or not name.startswith(EVENT_PREFIX):
            return None

        if name == "gemini_cli.api_request":
            # The pre-call twin of gemini_cli.api_response, carrying no
            # tokens at all -- kept as-is it would double-insert a fact row
            # (one real, one all-zero) for every turn, the same failure mode
            # `otlp/dialects/codex.py` avoids for Codex's own HTTP-status
            # `codex.api_request`. The billing row is minted from
            # api_response below, under this same name.
            return None

        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}
        if name == "gemini_cli.api_response":
            for source_key, canonical_key in _TOKEN_RENAME.items():
                if source_key in attributes:
                    kept[canonical_key] = attributes[source_key]
            if "reasoning_tokens" in kept:
                kept["reasoning_billed_in_output"] = "true"
            # tokenomics.fact_api_request is populated by `WHERE endsWith(event_name,
            # '.api_request')` (0025_fact_api_request_replacing.sql); Gemini
            # CLI's own name for this event ends in `.api_response`, so it
            # would otherwise never reach a fact row despite carrying the
            # tokens that price it.
            name = "gemini_cli.api_request"
        return Canonical(name, kept)
