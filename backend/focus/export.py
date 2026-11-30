"""Render a FOCUS window to CSV or Parquet and put it in object storage.

ClickHouse does the encoding. That is what keeps a Parquet writer out of the
dependency list and keeps the bytes identical to what the API returns.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from focus import columns, queries, storage

logger = logging.getLogger(__name__)

# Parquet is a single framed file, so unlike CSV it cannot be concatenated from
# pages. This is the ceiling for one export; a wider window must be split.
PARQUET_MAX_ROWS = 200_000

FORMATS = {
    "csv": ("CSV", "csv", "text/csv"),
    "parquet": ("Parquet", "parquet", "application/vnd.apache.parquet"),
}


class ExportTooLarge(ValueError):
    """More rows than one Parquet file may hold. Narrow the window."""


@dataclass(frozen=True)
class Export:
    location: str
    key: str
    fmt: str
    rows: int
    bytes: int


def object_key(tenant_slug: str, window: queries.Window, extension: str, prefix: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return (
        f"{prefix}/{tenant_slug}/{columns.DATASET}/"
        f"{window.start:%Y-%m-%d}_{window.end:%Y-%m-%d}/"
        f"focus-{columns.FOCUS_VERSION}-{stamp}.{extension}"
    )


def render(window: queries.Window, fmt: str) -> tuple[bytes, int]:
    """Bytes for one window, plus the row count they represent."""
    ch_format, _, _ = FORMATS[fmt]
    query = queries.FocusQuery(window.tenant_id)
    rows = query.count(window)

    if fmt == "parquet":
        if rows > PARQUET_MAX_ROWS:
            raise ExportTooLarge(
                f"{rows} rows exceeds the {PARQUET_MAX_ROWS}-row Parquet limit; "
                "export a shorter date range."
            )
        return query.raw(window, fmt=ch_format, limit=PARQUET_MAX_ROWS, offset=0), rows

    # CSVWithNames on the first page only, so the header appears exactly once.
    chunks: list[bytes] = []
    offset = 0
    while offset < rows or offset == 0:
        header = "CSVWithNames" if offset == 0 else "CSV"
        chunks.append(query.raw(window, fmt=header, limit=queries.EXPORT_CHUNK_ROWS, offset=offset))
        offset += queries.EXPORT_CHUNK_ROWS
    return b"".join(chunks), rows


def run(tenant_slug: str, window: queries.Window, fmt: str) -> Export:
    if fmt not in FORMATS:
        raise ValueError(f"Unsupported format {fmt!r}")

    _, extension, content_type = FORMATS[fmt]
    config = storage.config()
    body, rows = render(window, fmt)
    key = object_key(tenant_slug, window, extension, config.prefix)
    location = storage.put_object(key, body, content_type, config)

    logger.info(
        "FOCUS export written",
        extra={"tenant": tenant_slug, "rows": rows, "bytes": len(body), "format": fmt},
    )
    return Export(location=location, key=key, fmt=fmt, rows=rows, bytes=len(body))


__all__ = ["FORMATS", "PARQUET_MAX_ROWS", "Export", "ExportTooLarge", "object_key", "render", "run"]
