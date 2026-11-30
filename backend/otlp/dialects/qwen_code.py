"""Qwen Code: a fork of Gemini CLI, verified against upstream docs only.

**Not verified against the real, published binary** -- unlike every other
dialect in this package, which was built by running the actual CLI in
Docker against a fake endpoint (see `backend/tests/agent_e2e/`). Time did
not allow the same treatment here. Everything below comes from Qwen Code's
own telemetry docs (`docs/developers/development/telemetry.md` in
`QwenLM/qwen-code`) and the `QwenLM/qwen-code` source tree, cross-checked
against the already-verified `gemini_cli.py` dialect for the parts the fork
plausibly kept unchanged. Treat this as a documented starting point, not a
trusted implementation -- a container e2e test against the real
`@qwen-code/qwen-code` binary (mirroring
`backend/tests/agent_e2e/test_gemini_cli_container.py`) should land before
this is relied on for a real customer's bill.

What the docs say, and why it still needs a dialect despite the fork
otherwise sharing Gemini CLI's telemetry code:

- Event names are prefixed `qwen-code.` (a hyphen, unlike our internal
  snake_case tool key `qwen_code` -- `enrich.TOOL_BY_EVENT_PREFIX` maps the
  wire prefix to the tool name the same way every other entry does).
- Token-count attributes are spelled the same as Gemini CLI's
  (`input_token_count`, `output_token_count`, `cached_content_token_count`,
  `thoughts_token_count`) and need the same rename onto
  `enrich.TOKEN_ATTRIBUTES`' canonical names.
- The docs give `qwen-code.api_request` as an example event name, which
  would -- unlike Gemini CLI's `gemini_cli.api_response` -- already end in
  `.api_request` and reach `tokenomics.fact_api_request` on its own. Whether Qwen
  Code renamed the *response* event (the one carrying token counts) to
  `api_request`, or kept Gemini CLI's `api_response` split from a separate
  non-billing `api_request`, could not be confirmed from the docs alone.
  This dialect assumes the latter (mirroring Gemini CLI exactly) as the
  safer default: it costs nothing if the assumption is wrong and the real
  event is already named `api_request` with tokens on it (the rename below
  is then a no-op), but silently drops billing data if the assumption is
  backwards and this instead treats a real billing event as the
  non-billing one.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

SCOPE_PREFIX = "qwen-code"
EVENT_PREFIX = "qwen-code."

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
        "agent_name",
        "prompt_length",
    }
)


class QwenCodeDialect:
    tool = "qwen_code"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return scope_name.startswith(SCOPE_PREFIX)

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = attributes.get("event.name")
        if not name or not name.startswith(EVENT_PREFIX):
            return None

        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}

        # Only rename token attributes when they are actually present -- an
        # `api_request` event with no tokens at all (Gemini CLI's own
        # non-billing pre-call twin, if Qwen Code kept that split) must stay
        # dropped rather than become an all-zero fact row; see
        # otlp/dialects/gemini_cli.py for the identical reasoning.
        has_tokens = any(key in attributes for key in _TOKEN_RENAME)
        if name == "qwen-code.api_request" and not has_tokens:
            return None
        if has_tokens:
            for source_key, canonical_key in _TOKEN_RENAME.items():
                if source_key in attributes:
                    kept[canonical_key] = attributes[source_key]
            if "reasoning_tokens" in kept:
                kept["reasoning_billed_in_output"] = "true"
            name = "qwen-code.api_request"

        return Canonical(name, kept)
