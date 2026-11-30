"""Deterministic domain ids, shaped `{source}:{Type}:{connection_id}:{pk}`.

The idea is Apache DevLake's `didgen` (Apache-2.0). The same entity arriving
from a webhook and from a backfill produces the same id, so ingestion is
idempotent by construction rather than by lookup.
"""

from __future__ import annotations

SEPARATOR = ":"


def escape(part: str) -> str:
    # A pk containing the separator would make the id ambiguous to parse back.
    return part.replace("%", "%25").replace(SEPARATOR, "%3A")


def unescape(part: str) -> str:
    return part.replace("%3A", SEPARATOR).replace("%25", "%")


def domain_id(source: str, entity: str, connection_id: int | str, *pk: object) -> str:
    """Build a domain id. Every component must be non-empty."""
    parts = [str(value) for value in pk]
    if not source or not entity or not parts or any(not part for part in parts):
        raise ValueError(f"incomplete domain id: {source}/{entity}/{connection_id}/{parts}")
    return SEPARATOR.join(
        [escape(source), escape(entity), escape(str(connection_id)), *(escape(p) for p in parts)]
    )


def parse(value: str) -> tuple[str, str, str, list[str]]:
    parts = value.split(SEPARATOR)
    if len(parts) < 4:
        raise ValueError(f"not a domain id: {value}")
    source, entity, connection_id, *pk = (unescape(part) for part in parts)
    return source, entity, connection_id, list(pk)


__all__ = ["SEPARATOR", "domain_id", "escape", "parse", "unescape"]
