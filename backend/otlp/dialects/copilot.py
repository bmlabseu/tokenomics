"""GitHub Copilot: `agent/readers/local_usage.py` reads Copilot's six local
stores (CLI session-store, VS Code's OTel `agent-traces.db`, legacy
`events.jsonl` legs, VS Code `chatSessions` journals, workspace transcripts,
and JetBrains Nitrite stores) and emits our own canonical OTLP shape
directly, the same pass-through arrangement as `cursor.py` and the Kimi CLI
sidecar (`kimi_cli.py`).

Six sources feeding one dialect means one allowlist has to be honest about
every source's ceiling: no source here carries prompt or reply text past the
reader (JetBrains and the v3-style zero-token legs char-estimate locally and
upload only the resulting count), so nothing on this list needs to draw that
line per-source.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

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
        # Set "true" on rows a source char-estimated rather than measured
        # (JetBrains, workspace transcripts, token-less chat journals).
        "tokenomics.tokens_estimated",
        # Set "file_mtime" on rows with no real per-request timestamp.
        "tokenomics.ts_source",
    }
)


class CopilotDialect:
    tool = "copilot"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return scope_name == "tokenomics.reader.copilot" or (
            resource.get("service.name") == "tokenomics-local-reader-copilot"
        )

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = _event_name(record)
        if not name.startswith("copilot_chat."):
            return None
        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}
        return Canonical(name, kept)


def _event_name(record) -> str:
    """Same lookup as decode._event_name -- see cursor.py's identical helper."""
    name = getattr(record, "event_name", "")
    if name:
        return name
    for pair in record.attributes:
        if pair.key == "event.name":
            return pair.value.string_value
    if record.body.WhichOneof("value") == "string_value":
        return record.body.string_value
    return ""
