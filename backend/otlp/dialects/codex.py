"""Codex's own OTLP `LogRecord.event_name` field is not an event name.

Found empirically, not assumed: `docs/adding-an-agent.md` and `enrich.py`
treat Codex as "native, our shape" needing no dialect. Its wire-level
`event_name` field is real (unlike Claude Code, which leaves it empty), but
Codex's `tracing`-crate-to-OTLP bridge (`codex_otel`) populates it with the
Rust call site that emitted the record -- `"event
otel/src/events/session_telemetry.rs:570"` -- not a semantic name. The actual
event name (`codex.conversation_starts`, `codex.tool_result`, ...) lives only
in an `event.name` *attribute*. `decode.py`'s `_event_name()` checks the
dedicated field first and returns as soon as it is non-empty, so it never
reaches the attribute at all: every real Codex log record was silently
`rejected`, the same "ingests but never bills" failure this dialect exists to
close (see `otlp/dialects/claude_code.py` for the sibling bug on the other
side of the same helper).

Three more things needed a dialect rather than a plain rename, all confirmed
against the real, pinned CLI in `backend/tests/agent_e2e/test_codex_container.py`:

- Token counts are billed on `codex.sse_event` where `event.kind ==
  "response.completed"`, spelled `input_token_count`/`output_token_count`/
  `cached_token_count`/`reasoning_token_count` -- not the canonical
  `input_tokens`/`output_tokens`/`cache_read_tokens`/`reasoning_tokens`
  `enrich.TOKEN_ATTRIBUTES` reads unconditionally for every tool. Renamed
  here, the same way dsh's dialect renames DeepSeek's `usage.inputTokens`.
- The Responses API bills reasoning tokens as part of `output_token_count`,
  not on top of it (same accounting as DeepSeek's `completion_tokens`), so
  `reasoning_billed_in_output` is set to keep pricing from double-counting.
- `tokenomics.fact_api_request` is populated by `WHERE endsWith(event_name,
  '.api_request')` (`0025_fact_api_request_replacing.sql`), and Codex
  natively emits a *second*, non-billing `codex.api_request` (an HTTP
  status/duration record with no token counts at all). Passing both through
  under the same name would double-insert a request -- one real row, one
  all-zero row -- so the non-billing one is dropped here in favour of the
  `codex.sse_event`-derived row minted under the same name.

This also closes the real content-leak gap the container test found:
`codex.tool_result` carries the full shell command and its stdout in its own
`arguments`/`output` attributes, independently of `log_user_prompt`. Neither
is on this dialect's allowlist, so neither reaches a row -- the allowlist
model makes that the default rather than something to remember to exclude.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

# Every real scope name observed on the wire: the main event stream, and a
# metrics-shaped scope Codex bundles into the same /v1/logs export when no
# metrics_exporter is configured. Both are handled the same way here --
# `normalise` returns None for the metrics-shaped records because they carry
# no `event.name` attribute, which counts as `ignored`, not `rejected`.
SCOPE_PREFIX = "codex_otel"

# Codex's own token-count attributes, on codex.sse_event/response.completed,
# mapped onto the canonical names enrich.TOKEN_ATTRIBUTES reads for every
# tool. There is no cache-write concept in the Responses API's usage object,
# so cache_creation_tokens is left absent rather than guessed at.
_TOKEN_RENAME = {
    "input_token_count": "input_tokens",
    "output_token_count": "output_tokens",
    "cached_token_count": "cache_read_tokens",
    "reasoning_token_count": "reasoning_tokens",
}

ALLOWED_ATTRIBUTES = frozenset(
    {
        "conversation.id",
        "session.id",
        "prompt.id",
        "app.version",
        "terminal.type",
        "model",
        "slug",
        "provider_name",
        "reasoning_summary",
        "context_window",
        "max_output_tokens",
        "auto_compact_token_limit",
        "approval_policy",
        "sandbox_policy",
        "mcp_servers",
        "tool_name",
        "decision",
        "success",
        "prompt_length",
    }
)


class CodexDialect:
    tool = "codex"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return scope_name.startswith(SCOPE_PREFIX)

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = attributes.get("event.name")
        if not name:
            # The metrics-shaped scope's records, and anything else with no
            # semantic name to give -- understood, not billed on.
            return None

        if name == "codex.api_request":
            # The non-billing HTTP-status twin of the same name -- see the
            # module docstring on why keeping both would double-insert a row.
            return None

        if name == "codex.sse_event":
            return self._billing_row(attributes)

        kept = self._kept(attributes)
        return Canonical(name, kept)

    def _kept(self, attributes: dict[str, str]) -> dict[str, str]:
        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}
        # `session.id` is the literal join key every reader (enrich.py,
        # otlp_writer.py) looks for; Codex's own wire calls it
        # `conversation.id`.
        if "conversation.id" in attributes:
            kept["session.id"] = attributes["conversation.id"]
        return kept

    def _billing_row(self, attributes: dict[str, str]) -> Canonical | None:
        if attributes.get("event.kind") != "response.completed":
            # Every other sse_event kind (response.created, output_item.added,
            # ...) is turn-progress bookkeeping with no usage to bill on.
            return None
        # A response.completed sse_event carrying no token counts at all is
        # not a turn to bill -- Codex emits at least one of these per session
        # with no conversation.id and no usage, source unconfirmed (possibly
        # an internal warm-up or health-check call); keeping it would insert
        # an all-zero fact row with no session to join it to.
        if not any(key in attributes for key in _TOKEN_RENAME):
            return None

        kept = self._kept(attributes)
        for source_key, canonical_key in _TOKEN_RENAME.items():
            if source_key in attributes:
                kept[canonical_key] = attributes[source_key]
        if "reasoning_tokens" in kept:
            kept["reasoning_billed_in_output"] = "true"
        return Canonical("codex.api_request", kept)
