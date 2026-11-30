"""Cursor: no first-party OTLP export, so `agent/readers/local_usage.py`
reads Cursor's local SQLite store and emits our own canonical OTLP shape
directly -- the same arrangement as the Kimi CLI sidecar (see kimi_cli.py's
module docstring). It is another part of this codebase, not a foreign
vendor, but it still runs on a developer's laptop, so its output is an
assertion by an untrusted party: this dialect enforces the allowlist a
hostile or buggy build of the reader would otherwise bypass, not translate
anything.

The reader's own docstring credits CodeBurn (MIT) for the store schema and
dedup keys this dialect's attributes are shaped around; see
`docs/local-readers.md` and `LICENSING.md`'s Third-party licences section.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

# Everything the reader is allowed to assert onto a row. No file path, no
# bubble text, no workspace identity -- only the token/attribution facts the
# plan requires, so a reader compromise (or a future contributor's mistake)
# cannot smuggle Cursor chat content past this seam.
ALLOWED_ATTRIBUTES = frozenset(
    {
        "session.id",
        "model",
        "provider",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "reasoning_tokens",
        "request_id",
        "user.email",
        # Set "true" on rows the reader char-estimated (Cursor v3 zero-token
        # bubbles) rather than read as a real count -- feeds cost_basis.
        "tokenomics.tokens_estimated",
        # Set "file_mtime" on agentKv-fallback rows, which carry no per-message
        # timestamp of their own -- see local_usage.py's Cursor reader.
        "tokenomics.ts_source",
    }
)


class CursorDialect:
    tool = "cursor"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return scope_name == "tokenomics.reader.cursor" or (
            resource.get("service.name") == "tokenomics-local-reader-cursor"
        )

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = _event_name(record)
        if not name.startswith("cursor."):
            return None
        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}
        return Canonical(name, kept)


def _event_name(record) -> str:
    """Same lookup as decode._event_name, duplicated to avoid a dialect->decode
    import cycle -- see kimi_cli.py's identical helper for why.

    The reader always sets the LogRecord's dedicated `event_name` field
    (`local_usage.py`'s `_log_record_json`), so this is the only branch that
    fires in practice; the other two are kept so a future refactor of the
    reader that drops that field still resolves a name instead of silently
    matching nothing.
    """
    name = getattr(record, "event_name", "")
    if name:
        return name
    for pair in record.attributes:
        if pair.key == "event.name":
            return pair.value.string_value
    if record.body.WhichOneof("value") == "string_value":
        return record.body.string_value
    return ""
