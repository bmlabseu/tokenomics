"""The dialect seam: turns a vendor-shaped OTLP LogRecord into a canonical one.

Claude Code, Codex and friends already speak the shape `decode.py` expects: an
event name in a known namespace, with the interesting facts as flat string
attributes. A dialect exists for every vendor that does not -- one LogRecord
per event, with the useful payload buried in a structured `body` (dsh), or a
sidecar we do not otherwise trust to have followed our own redaction rules
(reasonix). A dialect's only job is to produce a `Canonical` record or refuse
to: it never gets to put a body, or anything not on its own allowlist, onto a
row.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from opentelemetry.proto.common.v1.common_pb2 import AnyValue


@dataclass(frozen=True)
class Canonical:
    """What a dialect hands back: an event name and flat string attributes.

    No `body` field, deliberately -- a dialect that normalised a body into
    attributes has already decided what is safe to keep, and re-attaching the
    original body here would undo that decision for whoever reads this later.
    """

    event_name: str
    attributes: dict[str, str]


class Dialect(Protocol):
    """Recognises one vendor's OTLP shape and normalises it to our own.

    `matches` is checked once per `scope_logs` block (OTLP groups records by
    instrumentation scope, and a vendor does not mix scopes mid-export), not
    per record, so it can be cheap and approximate. `normalise` runs per
    record and may return None for event types the vendor sends that we do
    not keep -- that is not an error, just not telemetry we store.
    """

    tool: str

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool: ...

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None: ...


def _any_value(value: AnyValue, *, max_depth: int, max_keys: int):
    kind = value.WhichOneof("value")
    if kind == "string_value":
        return value.string_value
    if kind == "int_value":
        return value.int_value
    if kind == "double_value":
        return value.double_value
    if kind == "bool_value":
        return value.bool_value
    if kind == "bytes_value":
        return value.bytes_value.hex()
    if kind == "kvlist_value":
        if max_depth <= 0:
            return {}
        out = {}
        for pair in value.kvlist_value.values:
            if len(out) >= max_keys:
                break
            out[pair.key] = _any_value(pair.value, max_depth=max_depth - 1, max_keys=max_keys)
        return out
    if kind == "array_value":
        if max_depth <= 0:
            return []
        out = []
        for item in value.array_value.values:
            if len(out) >= max_keys:
                break
            out.append(_any_value(item, max_depth=max_depth - 1, max_keys=max_keys))
        return out
    return None


def kvlist_to_dict(value: AnyValue, *, max_depth: int = 4, max_keys: int = 64) -> dict:
    """Recursively converts a kvlist/array-shaped AnyValue to plain Python.

    Bounded on both depth and width and never raises: this runs on a body a
    vendor's SDK constructed, not one we control, so a deliberately or
    accidentally deep/wide structure must degrade to "whatever fits" rather
    than blow the stack or the request. Anything past the bound is dropped,
    not truncated mid-structure -- a partial dict silently missing keys is a
    worse failure mode than a smaller-but-complete one.
    """
    try:
        if value.WhichOneof("value") != "kvlist_value":
            return {}
        result = _any_value(value, max_depth=max_depth, max_keys=max_keys)
        return result if isinstance(result, dict) else {}
    except Exception:
        return {}
