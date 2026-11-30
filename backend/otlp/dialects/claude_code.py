"""Claude Code's real log events carry no `claude_code.` prefix at all.

Found empirically, not assumed: `docs/adding-an-agent.md` and `enrich.py`
both treat Claude Code as "native, our shape" needing no dialect, on the
strength of its metrics, which genuinely are named `claude_code.token.usage`
etc. But a real Claude Code session's **log** records (captured from the
pinned binary in `backend/tests/containers/claude_code/` against a fake
Anthropic API) set `event.name` to the bare event -- `api_request`,
`user_prompt`, `tool_decision`, `assistant_response` -- with the
`claude_code` identification living only in the instrumentation scope name,
`com.anthropic.claude_code.events`. Every one of those bare names fails
`decode.py`'s `name.startswith(prefix)` acceptance check against
`TOOL_BY_EVENT_PREFIX`, so without this dialect every real Claude Code log
record is silently `rejected` -- the exact "ingests but never bills" failure
mode `docs/adding-an-agent.md` warns a new dialect exists to avoid.

Attributes are already flat and already spelled the way `enrich.py` expects
(`input_tokens`, `output_tokens`, `cache_read_tokens`,
`cache_creation_tokens`, `cost_usd`/`cost_usd_micros`, `model`) -- this
dialect only supplies the missing event-name prefix and the same explicit
allowlist every other dialect enforces, so a future Claude Code release
cannot smuggle a new attribute onto a row unreviewed. `prompt` and `response`
are already stripped by `decode.py`'s generic `CONTENT_ATTRIBUTES` before a
dialect ever sees them; they are named here anyway, in the excluded set, so
the redaction is visible from this file alone and does not depend on a reader
also knowing decode.py's separate list.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

SCOPE_NAME = "com.anthropic.claude_code.events"

ALLOWED_ATTRIBUTES = frozenset(
    {
        "session.id",
        "user.id",
        "app.version",
        "app.entrypoint",
        "terminal.type",
        "event.timestamp",
        "event.sequence",
        # An opaque correlation id for the turn, not the prompt itself.
        "prompt.id",
        "prompt_length",
        "response_length",
        "model",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "cache_creation_1h_tokens",
        "cost_usd",
        "cost_usd_micros",
        "duration_ms",
        "speed",
        "query_source",
        "effort",
        "decision",
        "source",
        "tool_name",
        "tool_use_id",
        "tool_source",
        "success",
        "tool_input_size_bytes",
        "tool_result_size_bytes",
        "hook_event",
        "hook_name",
        "hook_type",
        "num_hooks",
        "num_success",
        "num_blocking",
        "num_non_blocking_error",
        "num_cancelled",
        "total_duration_ms",
        "managed_only",
        "hook_source",
        "safe_mode",
    }
)


class ClaudeCodeDialect:
    tool = "claude_code"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return scope_name == SCOPE_NAME

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = attributes.get("event.name") or _event_name(record)
        if not name:
            return None
        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}
        return Canonical(f"claude_code.{name}", kept)


def _event_name(record) -> str:
    """Same lookup as decode._event_name, duplicated to avoid a dialect->decode
    import (decode.py imports dialects; the reverse would cycle). `attributes`
    passed to `normalise` has already been through decode.py's own allowlist
    filtering, which is why this checks the raw record too: a future Claude
    Code release moving `event.name` onto the dedicated LogRecord field, or a
    record whose `event.name` attribute got redacted for some other reason,
    should not silently stop matching.
    """
    name = getattr(record, "event_name", "")
    if name:
        return name
    for pair in record.attributes:
        if pair.key == "event.name":
            return pair.value.string_value
    return ""
