"""Kimi CLI sidecar: a pass-through validator, not a translator.

Like Reasonix, Kimi CLI has no OpenTelemetry export of its own -- the sidecar
(`agent/adapters/kimi-cli-tokenomics/`) reads its `wire.jsonl` session transcript
and emits our own canonical OTLP shape directly. It is another part of this
codebase, not a foreign vendor, but it runs on a developer's machine like
everything else that talks to the receiver, so its output is still an
assertion by an untrusted party: this dialect enforces the same allowlist a
hostile or buggy build of the sidecar would otherwise bypass, not to reshape
anything.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

# Every attribute the sidecar is allowed to assert. Anything else is dropped
# rather than passed through, because "the sidecar is ours" is not the same
# guarantee as "the sidecar's output is safe to store verbatim".
ALLOWED_ATTRIBUTES = frozenset(
    {
        "session.id",
        "model",
        "provider",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "request_id",
    }
)


class KimiCliDialect:
    tool = "kimi_cli"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return resource.get("service.name") == "kimi-cli-tokenomics" or scope_name == (
            "tokenomics.kimi-cli-sidecar"
        )

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        name = _event_name(record)
        if not name.startswith("kimi_cli."):
            return None
        kept = {key: value for key, value in attributes.items() if key in ALLOWED_ATTRIBUTES}
        return Canonical(name, kept)


def _event_name(record) -> str:
    """Same lookup as decode._event_name, duplicated to avoid a dialect->decode
    import: decode.py imports dialects, so the reverse import would cycle.

    The sidecar always sets the LogRecord's `body` to a plain string
    (`tokenomics-kimi-cli-sidecar.py`'s own `_log_record`), so this is the only
    branch that ever fires in practice; the other two are kept so a
    body-shape change in the sidecar still resolves a name instead of
    silently matching nothing, the same defensive stance reasonix.py takes.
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
