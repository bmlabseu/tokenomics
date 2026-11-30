"""Reasonix sidecar: a pass-through validator, not a translator.

Unlike dsh, the Reasonix sidecar (agent/adapters/) already emits records in
our own canonical shape -- it is another part of this codebase, not a foreign
vendor. But it runs on a developer's machine like everything else that talks
to the receiver, so its output is still an assertion by an untrusted party,
not a fact: this dialect exists to enforce the same allowlist a hostile or
buggy build of the sidecar would otherwise bypass, not to reshape anything.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

# Every attribute the sidecar is allowed to assert. Anything else -- a stray
# `prompt`, a future field nobody reviewed -- is dropped rather than passed
# through, because "the sidecar is ours" is not the same guarantee as "the
# sidecar's output is safe to store verbatim".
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
        "reasoning_billed_in_output",
        "finish_reason",
        "request_id",
        "turn",
        "duration_ms",
        "tool_name",
        "success",
        # tool.before/tool.after pairing (tokenomics-reasonix-sidecar.py's own
        # `call_id = f"{session}:{n}"`) -- there is no call id on Reasonix's
        # own wire, so this one is entirely our own minting, not a
        # pass-through of anything Reasonix asserts.
        "call_id",
    }
)


class ReasonixDialect:
    tool = "reasonix"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return resource.get("service.name") == "reasonix-tokenomics" or scope_name == (
            "tokenomics.reasonix-sidecar"
        )

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = _event_name(record)
        if not name.startswith("reasonix."):
            return None
        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}
        return Canonical(name, kept)


def _event_name(record) -> str:
    """Same lookup as decode._event_name, duplicated to avoid a dialect->decode
    import: decode.py imports dialects, so the reverse import would cycle.

    Reasonix's sidecar always sets `event_name` on the LogRecord (it is our own
    code), but the other two lookups are kept so a body-only export -- the
    shape this whole dialect exists to validate defensively against -- still
    resolves a name instead of silently matching nothing.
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
