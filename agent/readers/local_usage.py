#!/usr/bin/env python3
"""Local-file usage reader for Cursor and GitHub Copilot.

Neither tool has a client-side OpenTelemetry exporter Tokenomics can point at
directly (Copilot's JetBrains plugin never will; Cursor's only OTLP path is
an Enterprise-beta server-side push). Both already write their own local
history to disk, so this reader reads those files on a schedule (cron /
launchd, not per-tool-call) and uploads the token counts and attribution
facts Tokenomics needs -- never a prompt, a reply, or a file path. See
`docs/local-readers.md` for the full source list, precedence rules and
privacy statement.

This is intentionally a separate program from `agent/hooks/cc_context.py`,
not a mode of it: the hook fires on every tool call and must never open a
database, while this reader's whole job is exactly that, on its own
schedule. It shares the hook's operating rules -- stdlib only, every
external call bounded, exits 0 unconditionally -- because a scheduled task
that throws a traceback into a developer's cron mailbox is still better than
one that leaves a corrupt lockfile behind, but a `--status` an operator can
trust is the actual point.

CodeBurn (MIT) is the source for which files each tool writes, the
precedence between Copilot's six local sources, the dedup-key shapes, the
cache-inclusive-input convention, the cumulative-rollup-to-per-leg-delta
arithmetic, and the latin-1 byte scan for JetBrains' Nitrite store. Ideas and
small logic are ported; no large block is copied verbatim, and the wire
attributes below are Tokenomics's own -- see `LICENSING.md`'s Third-party licences
section for the full notice.

Safety notes that matter more than anything else in this file:
  * Every SQLite database is copied (with its `-wal`/`-shm` siblings, if
    present) to a temp directory before it is ever opened. The live
    database -- the one Cursor or VS Code has open right now -- is never
    touched.
  * Where a store has no real token count, a token count is estimated from
    a **character count** computed locally; the text itself never leaves
    this process, and the row is marked `tokenomics.tokens_estimated="true"`.
  * Cost is never computed here. Every dollar figure Tokenomics shows is derived
    server-side from its own dated price book (CLAUDE.md invariant 5).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1
USER_AGENT = f"tokenomics-local-usage-reader/{SCHEMA_VERSION}"

STATE_DIR = Path(os.environ.get("TOKENOMICS_STATE_DIR") or Path.home() / ".claude" / "tokenomics")
SPOOL_PATH = STATE_DIR / "reader-spool.jsonl"
WATERMARKS_DIR = STATE_DIR / "readers"

# A backend outage or a laptop offline for a week must not fill the disk.
SPOOL_MAX_BYTES = 5_000_000
UPLOAD_BATCH_SIZE = 200
DB_TIMEOUT_S = 5
UPLOAD_TIMEOUT_S = 15

CHARS_PER_TOKEN = 4
CURSOR_LOOKBACK_DAYS = 180
# Bounds one sync's worth of work per source so a multi-GB store on a power
# user's machine cannot turn a 15-minute cron slot into an hours-long scan.
MAX_ROWS_PER_SOURCE = 20_000
QUIET_WINDOW_SECONDS = 24 * 3600

TOKENOMICS_ENDPOINT_ENV = "TOKENOMICS_ENDPOINT"
TOKENOMICS_TOKEN_ENV = "TOKENOMICS_TOKEN"  # noqa: S105 -- the env var's NAME, not a credential

SCOPE_CURSOR = "tokenomics.reader.cursor"
SCOPE_COPILOT = "tokenomics.reader.copilot"


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def estimate_tokens(chars: int) -> int:
    """CodeBurn's own rule of thumb (`src/token-estimate.ts`): ~4 characters
    per token. Never exact, always disclosed via `tokenomics.tokens_estimated`."""
    if chars <= 0:
        return 0
    return _ceil_div(chars, CHARS_PER_TOKEN)


def now_epoch() -> float:
    return time.time()


def parse_timestamp(raw: object) -> float | None:
    """Best-effort epoch-seconds parse of a Cursor/Copilot timestamp.

    Handles ISO 8601 (optionally trailing 'Z' or a space instead of 'T', the
    zoneless shape SQLite's own `datetime('now')` writes), and a bare epoch
    in seconds, milliseconds or nanoseconds.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        if value <= 0:
            return None
        if value > 1e15:
            return value / 1e9
        if value > 1e12:
            return value / 1e3
        return value
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.replace(".", "", 1).isdigit():
            try:
                return parse_timestamp(float(text))
            except ValueError:
                return None
        candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        if "T" not in candidate and " " in candidate:
            candidate = candidate.replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    return None


def provider_for_model(model: str) -> str:
    """Model-prefix inference (Feature 5 plan): claude-* / gpt-* / gemini-*.

    Empty on anything else -- unpriced-loud rather than a guess; the pricing
    engine reports an unrecognised (model, provider) pair rather than
    silently mispricing it as the wrong vendor.
    """
    if not model:
        return ""
    lowered = model.lower()
    if lowered.startswith(("claude-", "claude_")):
        return "anthropic"
    if lowered.startswith(("gpt-", "gpt_", "o1", "o3")):
        return "openai"
    if lowered.startswith(("gemini-", "gemini_")):
        return "google"
    return ""


def provider_for_tool_call_id(tool_call_id: str) -> str:
    """Copilot tool-call id prefix inference (docs/providers/copilot.md).

    Bedrock/Vertex checked before the bare `toolu_` prefix they both start
    with, so a Bedrock- or Vertex-routed Claude call lands unpriced-loud
    under its own provider rather than silently mispriced as `anthropic`'s
    direct-API rate.
    """
    if not tool_call_id:
        return ""
    if tool_call_id.startswith("toolu_bdrk_"):
        return "bedrock"
    if tool_call_id.startswith("toolu_vrtx_"):
        return "vertex"
    if tool_call_id.startswith(("toolu_", "tooluse_")):
        return "anthropic"
    if tool_call_id.startswith("call_"):
        return "openai"
    return ""


def _provider_from_tool_requests(tool_requests: object) -> str:
    if not isinstance(tool_requests, list):
        return ""
    for entry in tool_requests:
        if not isinstance(entry, dict):
            continue
        tool_call_id = entry.get("toolCallId")
        if isinstance(tool_call_id, str):
            provider = provider_for_tool_call_id(tool_call_id)
            if provider:
                return provider
    return ""


def _atomic_write_json(path: Path, value: object) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(value))
        tmp.replace(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# per-source watermarks
# ---------------------------------------------------------------------------


def _watermark_path(source: str) -> Path:
    return WATERMARKS_DIR / f"{source}.json"


def load_watermark(source: str) -> dict:
    try:
        return json.loads(_watermark_path(source).read_text())
    except (OSError, ValueError):
        return {}


def save_watermark(source: str, value: dict) -> None:
    _atomic_write_json(_watermark_path(source), value)


# ---------------------------------------------------------------------------
# spool: records awaiting upload, grouped by OTLP scope / endpoint
# ---------------------------------------------------------------------------


def spool_entry(entry: dict) -> None:
    """Append one `{"kind": "logs"|"session-context", ...}` envelope.

    Mirrors `cc_context.py`'s own `spool()`: bounded file size (drop the
    oldest half rather than grow unboundedly while the backend is down),
    append-only, and every failure swallowed -- a full disk must not raise
    out of a reader whose whole job is to run quietly on a schedule.
    """
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if SPOOL_PATH.exists() and SPOOL_PATH.stat().st_size > SPOOL_MAX_BYTES:
            lines = SPOOL_PATH.read_text().splitlines()
            SPOOL_PATH.write_text("\n".join(lines[len(lines) // 2 :]) + "\n")
        with SPOOL_PATH.open("a") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError:
        pass


def spool_log_record(scope: str, record: dict) -> None:
    spool_entry({"kind": "logs", "scope": scope, "record": record})


def spool_session_context(record: dict) -> None:
    spool_entry({"kind": "session-context", "record": record})


def _read_spool() -> list[dict]:
    try:
        lines = SPOOL_PATH.read_text().splitlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries


def flush_spool() -> dict:
    """Upload everything spooled so far. Returns a small summary dict.

    Grouped by (kind, scope) so a Cursor batch and a Copilot batch become
    separate OTLP export requests (each dialect only ever sees its own
    scope) and session-context records go to the ingest endpoint instead.
    Whatever a batch fails to send is written back to the spool for the next
    run, the same rename-drain-requeue shape `cc_context.py.flush()` uses so
    a concurrent `spool_entry()` call never loses a write out from under it.
    """
    endpoint = os.environ.get(TOKENOMICS_ENDPOINT_ENV)
    token = os.environ.get(TOKENOMICS_TOKEN_ENV)
    summary = {"uploaded": 0, "requeued": 0}
    if not SPOOL_PATH.exists():
        return summary
    if not endpoint or not token:
        return summary

    drain_path = STATE_DIR / f"reader-spool.draining.{os.getpid()}.jsonl"
    try:
        SPOOL_PATH.rename(drain_path)
    except OSError:
        return summary
    try:
        pending = drain_path.read_text().splitlines()
    except OSError:
        return summary
    finally:
        try:
            drain_path.unlink()
        except OSError:
            pass

    entries = []
    for line in pending:
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue

    groups: dict[tuple[str, str], list[dict]] = {}
    for entry in entries:
        key = (entry.get("kind", ""), entry.get("scope", ""))
        groups.setdefault(key, []).append(entry["record"])

    unsent: list[dict] = []
    for (kind, scope), records in groups.items():
        for start in range(0, len(records), UPLOAD_BATCH_SIZE):
            batch = records[start : start + UPLOAD_BATCH_SIZE]
            if kind == "logs":
                ok = post_logs(endpoint, token, scope, batch)
            else:
                ok = post_session_context(endpoint, token, batch)
            if ok:
                summary["uploaded"] += len(batch)
            else:
                summary["requeued"] += len(batch)
                for record in batch:
                    unsent.append({"kind": kind, "scope": scope, "record": record})

    if unsent:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            with SPOOL_PATH.open("a") as handle:
                for entry in unsent:
                    handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
        except OSError:
            pass
    return summary


# ---------------------------------------------------------------------------
# OTLP JSON construction (ExportLogsServiceRequest, protobuf-JSON mapping)
# ---------------------------------------------------------------------------


def _log_record_json(record: dict) -> dict:
    ts_nano = round(record["timestamp"] * 1_000_000_000)
    return {
        "timeUnixNano": str(ts_nano),
        "eventName": record["event_name"],
        "attributes": [
            {"key": key, "value": {"stringValue": str(value)}}
            for key, value in record["attributes"].items()
        ],
    }


def _resource_service_name(scope: str) -> str:
    # Matches the dialects' own resource fallback check
    # (backend/otlp/dialects/{cursor,copilot}.py) in case a future export
    # loses the scope name but keeps the resource.
    suffix = scope.rsplit(".", 1)[-1]
    return f"tokenomics-local-reader-{suffix}"


def build_export_request(scope: str, records: list[dict]) -> dict:
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {
                            "key": "service.name",
                            "value": {"stringValue": _resource_service_name(scope)},
                        }
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {"name": scope},
                        "logRecords": [_log_record_json(record) for record in records],
                    }
                ],
            }
        ]
    }


def post_logs(endpoint: str, token: str, scope: str, records: list[dict]) -> bool:
    if not records:
        return True
    body = json.dumps(build_export_request(scope, records)).encode("utf-8")
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/v1/logs",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        # A 4xx will never be accepted on retry; treat it as handled so it
        # does not sit in the spool forever blocking everything behind it.
        return 400 <= exc.code < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def post_session_context(endpoint: str, token: str, records: list[dict]) -> bool:
    if not records:
        return True
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/api/v1/ingest/session-context",
        data=json.dumps({"records": records}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        return 400 <= exc.code < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def make_log_record(
    *,
    event_name: str,
    session_id: str,
    model: str,
    provider: str,
    request_id: str,
    timestamp: float,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    reasoning_tokens: int = 0,
    estimated: bool = False,
    ts_source: str = "",
    user_email: str = "",
) -> dict:
    """One event, shaped exactly like the allowlists in
    `backend/otlp/dialects/{cursor,copilot}.py` expect. Never a body, never
    free text -- everything here is a count, an id, or a closed-vocabulary
    flag.
    """
    attributes = {
        "session.id": session_id,
        "model": model or "",
        "provider": provider or "",
        "input_tokens": str(int(input_tokens)),
        "output_tokens": str(int(output_tokens)),
        "cache_read_tokens": str(int(cache_read_tokens)),
        "cache_creation_tokens": str(int(cache_creation_tokens)),
        "reasoning_tokens": str(int(reasoning_tokens)),
        "request_id": request_id,
    }
    if estimated:
        attributes["tokenomics.tokens_estimated"] = "true"
    if ts_source:
        attributes["tokenomics.ts_source"] = ts_source
    if user_email:
        attributes["user.email"] = user_email
    return {"event_name": event_name, "attributes": attributes, "timestamp": timestamp}


def make_session_context_record(
    *, session_id: str, tool: str, repo_remote: str, timestamp: float
) -> dict:
    """A `SessionStart`-shaped record for `ingest.views.SessionContextView`,
    carrying only a repository remote a store declared for itself -- never a
    branch, a commit, or a file path (this reader has none of those to
    give). Repo attribution then rides the same ASOF timeline join every
    other tool's session does (CLAUDE.md invariant 7)."""
    return {
        "schema_version": 1,
        "session_id": session_id,
        "event": "SessionStart",
        "ts": timestamp,
        "tool": tool,
        "repo_remote": repo_remote,
    }


# ---------------------------------------------------------------------------
# SQLite: always a copy, never the live file
# ---------------------------------------------------------------------------


class ReadonlyCopy:
    """Copies a SQLite db (+ `-wal`/`-shm`) to a temp dir and connects to the
    copy. `PRAGMA query_only` refuses writes at the SQL layer; a plain (not
    URI `mode=ro`) connection is used because SQLite's read-only URI mode can
    refuse to open a WAL database at all without write access to a `-shm`
    it needs to create -- since this is already a throwaway copy nobody else
    reads, letting SQLite manage its own WAL bookkeeping there costs nothing
    and avoids that failure mode entirely. The live file is never opened.
    """

    def __init__(self, source: Path):
        self.source = source
        self.tempdir: Path | None = None
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection | None:
        if not self.source.exists():
            return None
        self.tempdir = Path(tempfile.mkdtemp(prefix="tokenomics-reader-"))
        dest = self.tempdir / self.source.name
        try:
            shutil.copyfile(self.source, dest)
            for suffix in ("-wal", "-shm"):
                sibling = self.source.with_name(self.source.name + suffix)
                if sibling.exists():
                    shutil.copyfile(sibling, self.tempdir / (self.source.name + suffix))
            conn = sqlite3.connect(str(dest), timeout=DB_TIMEOUT_S)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = 1")
            self.conn = conn
            return conn
        except OSError:
            self._cleanup()
            return None

    def __exit__(self, *exc_info) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
        self._cleanup()

    def _cleanup(self) -> None:
        if self.tempdir is not None:
            shutil.rmtree(self.tempdir, ignore_errors=True)


def stat_identity(path: Path) -> dict:
    try:
        st = path.stat()
        return {"mtime_ms": int(st.st_mtime * 1000), "size": st.st_size}
    except OSError:
        return {"mtime_ms": 0, "size": 0}


def _db_replaced(watermark: dict, identity: dict) -> bool:
    """A smaller file than last time means the store was recreated (a reset
    CLI, a restored backup) and AUTOINCREMENT ids may have restarted --
    resuming from the old high-water mark would silently skip its rows.
    """
    return bool(watermark) and identity["size"] < watermark.get("db_size", 0)


# ---------------------------------------------------------------------------
# Cursor (stage 5a) -- docs/providers/cursor.md, src/providers/cursor.ts
# ---------------------------------------------------------------------------


def cursor_db_path() -> Path:
    override = os.environ.get("TOKENOMICS_CURSOR_DB")
    if override:
        return Path(override)
    home = Path.home()
    system = platform.system()
    if system == "Darwin":
        return (
            home
            / "Library"
            / "Application Support"
            / "Cursor"
            / "User"
            / "globalStorage"
            / "state.vscdb"
        )
    if system == "Windows":
        return home / "AppData" / "Roaming" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    return home / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb"


_CURSOR_BUBBLE_COLUMNS = """
    key AS bubble_key,
    ROWID AS rid,
    json_extract(value, '$.tokenCount.inputTokens') AS input_tokens,
    json_extract(value, '$.tokenCount.outputTokens') AS output_tokens,
    json_extract(value, '$.modelInfo.modelName') AS model,
    json_extract(value, '$.createdAt') AS created_at,
    json_extract(value, '$.requestId') AS request_id,
    json_extract(value, '$.type') AS bubble_type,
    length(json_extract(value, '$.text')) AS text_length
"""


def _cursor_composer_id(bubble_key: str) -> str | None:
    """`bubbleId:<composerId>:<bubbleUuid>` -> composerId.

    Rejects a composer segment containing a control character: real Cursor
    data uses this for tool-call sub-composer rows
    (`bubbleId:task-call_xxxx\\nfc_yyyy:<uuid>`), which are not standalone
    conversations and would otherwise inflate the unallocated bucket's
    session count (ported from `cursor.ts`'s `parseComposerIdFromKey`).
    """
    parts = bubble_key.split(":", 2)
    if len(parts) < 3 or not parts[1]:
        return None
    composer_id = parts[1]
    if any(ch in composer_id for ch in ("\r", "\n", "\x00")):
        return None
    return composer_id


def _cursor_bubbles(conn: sqlite3.Connection, watermark: dict) -> tuple[list[dict], int]:
    after_rowid = int(watermark.get("max_rowid_seen", 0) or 0)
    params: list[object] = []
    where = "key LIKE 'bubbleId:%'"
    if after_rowid:
        where += " AND ROWID > ?"
        params.append(after_rowid)
    else:
        floor = now_epoch() - CURSOR_LOOKBACK_DAYS * 86400
        floor_iso = datetime.fromtimestamp(floor, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        where += " AND json_extract(value, '$.createdAt') IS NOT NULL"
        where += " AND json_extract(value, '$.createdAt') > ?"
        params.append(floor_iso)
    # Column list and WHERE fragments are module constants; values are bound.
    sql = f"SELECT {_CURSOR_BUBBLE_COLUMNS} FROM cursorDiskKV WHERE {where} ORDER BY ROWID ASC LIMIT ?"  # noqa: E501, S608
    params.append(MAX_ROWS_PER_SOURCE)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return [], after_rowid
    max_rowid = after_rowid
    for row in rows:
        max_rowid = max(max_rowid, row["rid"] or 0)
    return rows, max_rowid


_CURSOR_AGENTKV_COLUMNS = """
    ROWID AS rid,
    json_extract(value, '$.role') AS role,
    json_extract(value, '$.providerOptions.cursor.requestId') AS request_id,
    json_extract(value, '$.providerOptions.cursor.modelName') AS model,
    length(json_extract(value, '$.content')) AS content_length
"""


def _cursor_agentkv_fallback(
    conn: sqlite3.Connection, bubble_request_ids: set[str], db_identity: dict
) -> list[dict]:
    """Sessions that exist only as agentKv blobs (older builds, background
    runs) with no bubble carrying their requestId. agentKv has no per-message
    timestamp, so these get the database file's own mtime.
    """
    sql = (
        f"SELECT {_CURSOR_AGENTKV_COLUMNS} FROM cursorDiskKV "  # noqa: S608
        "WHERE key LIKE 'agentKv:blob:%' ORDER BY ROWID ASC LIMIT ?"
    )
    try:
        rows = conn.execute(sql, (MAX_ROWS_PER_SOURCE,)).fetchall()
    except sqlite3.Error:
        return []

    # Buckets keyed by requestId: only the turn-opening row carries one, so a
    # running current-id is carried across rows the way the agent's own
    # stream write order guarantees (ported from `loadAgentStreams`).
    buckets: dict[str, dict] = {}
    current_id: str | None = None
    for row in rows:
        if row["request_id"]:
            current_id = row["request_id"]
        if not current_id or current_id in bubble_request_ids:
            continue
        bucket = buckets.setdefault(
            current_id, {"user_chars": 0, "assistant_chars": 0, "model": None}
        )
        if row["model"] and not bucket["model"]:
            bucket["model"] = row["model"]
        length = row["content_length"] or 0
        if row["role"] in ("user", "system", "tool"):
            bucket["user_chars"] += length
        elif row["role"] == "assistant":
            bucket["assistant_chars"] += length

    records = []
    timestamp = parse_timestamp(db_identity.get("mtime_ms", 0) / 1000) or now_epoch()
    for request_id, bucket in buckets.items():
        input_tokens = estimate_tokens(bucket["user_chars"])
        output_tokens = estimate_tokens(bucket["assistant_chars"])
        if input_tokens == 0 and output_tokens == 0:
            continue
        model = bucket["model"] or ""
        records.append(
            make_log_record(
                event_name="cursor.api_request",
                session_id=request_id,
                model=model,
                provider=provider_for_model(model),
                request_id=f"cursor:agentKv:{request_id}",
                timestamp=timestamp,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated=True,
                ts_source="file_mtime",
            )
        )
    return records


def sync_cursor(*, dry_run: bool) -> list[dict]:
    db_path = cursor_db_path()
    watermark = load_watermark("cursor")
    identity = stat_identity(db_path)
    if _db_replaced(watermark, identity):
        watermark = {}

    with ReadonlyCopy(db_path) as conn:
        if conn is None:
            return []
        try:
            conn.execute("SELECT 1 FROM cursorDiskKV LIMIT 1")
        except sqlite3.Error:
            return []

        bubble_rows, max_rowid = _cursor_bubbles(conn, watermark)
        records = []
        bubble_request_ids: set[str] = set()
        for row in bubble_rows:
            composer_id = _cursor_composer_id(row["bubble_key"])
            if not composer_id:
                continue
            if row["request_id"]:
                bubble_request_ids.add(row["request_id"])

            input_tokens = int(row["input_tokens"] or 0)
            output_tokens = int(row["output_tokens"] or 0)
            estimated = False
            if input_tokens == 0 and output_tokens == 0:
                text_length = row["text_length"] or 0
                if text_length <= 0:
                    continue
                # Cursor v3 stopped writing per-bubble token counts; fall
                # back to a character estimate. Type 1 is a user turn (an
                # input to the model), anything else an assistant reply.
                if row["bubble_type"] == 1:
                    input_tokens = estimate_tokens(text_length)
                else:
                    output_tokens = estimate_tokens(text_length)
                estimated = True

            timestamp = parse_timestamp(row["created_at"]) or now_epoch()
            model = row["model"] or ""
            records.append(
                make_log_record(
                    event_name="cursor.api_request",
                    session_id=composer_id,
                    model=model,
                    provider=provider_for_model(model),
                    request_id=f"cursor:bubble:{row['bubble_key']}",
                    timestamp=timestamp,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    estimated=estimated,
                )
            )

        records.extend(_cursor_agentkv_fallback(conn, bubble_request_ids, identity))

    if not dry_run:
        save_watermark(
            "cursor",
            {
                "db_mtime_ms": identity["mtime_ms"],
                "db_size": identity["size"],
                "max_rowid_seen": max_rowid,
            },
        )
    return records


# ---------------------------------------------------------------------------
# Copilot CLI session store (stage 5a) -- docs/providers/copilot.md
# ---------------------------------------------------------------------------


def copilot_session_store_path() -> Path:
    override = os.environ.get("TOKENOMICS_COPILOT_SESSION_STORE_DB")
    if override:
        return Path(override)
    return Path.home() / ".copilot" / "session-store.db"


_SESSION_STORE_BASE_COLUMNS = (
    "e.id, e.session_id, e.model, e.input_tokens, e.cache_read_tokens, "
    "e.cache_write_tokens, e.reasoning_tokens, e.created_at, "
    "s.cwd, s.repository, s.created_at AS session_created_at"
)
_SESSION_STORE_FROM = " FROM assistant_usage_events e LEFT JOIN sessions s ON s.id = e.session_id"
# Widest (billing metadata + initiator/output_tokens) first, narrowing one
# optional rung at a time down to the columns every schema has -- an older
# store simply parses without the enrichment rather than being rejected.
_SESSION_STORE_SELECTS = [
    f"SELECT {_SESSION_STORE_BASE_COLUMNS}, e.total_nano_aiu, e.request_multiplier, "
    f"e.initiator, e.output_tokens{_SESSION_STORE_FROM}",
    f"SELECT {_SESSION_STORE_BASE_COLUMNS}, e.total_nano_aiu, "
    f"e.request_multiplier{_SESSION_STORE_FROM}",
    f"SELECT {_SESSION_STORE_BASE_COLUMNS}{_SESSION_STORE_FROM}",
]


def _session_store_rows(conn: sqlite3.Connection, after_id: int) -> list[sqlite3.Row]:
    for select in _SESSION_STORE_SELECTS:
        sql = f"{select} WHERE e.id > ? ORDER BY e.id ASC LIMIT ?"
        try:
            return conn.execute(sql, (after_id, MAX_ROWS_PER_SOURCE)).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such column" in str(exc).lower() and select != _SESSION_STORE_SELECTS[-1]:
                continue
            return []
    return []


def _row_get(row: sqlite3.Row, key: str, default=None):
    return row[key] if key in row.keys() else default


def sync_copilot_session_store(
    *, dry_run: bool
) -> tuple[list[dict], list[dict], set[str], dict[tuple[str, str], dict]]:
    """Returns (log records, session-context records, sessions with any
    store row, per-(session, model) summed token components).

    The last two feed `sync_copilot_jsonl`'s precedence rule: a session with
    rows here is never double-billed by its `events.jsonl` shutdown rollup.
    """
    db_path = copilot_session_store_path()
    watermark = load_watermark("copilot-session-store")
    identity = stat_identity(db_path)
    if _db_replaced(watermark, identity):
        watermark = {}
    after_id = int(watermark.get("max_id_seen", 0) or 0)

    records: list[dict] = []
    context_records: list[dict] = []
    # Seeded from the watermark so a session whose store rows were read in an
    # earlier sync still takes precedence over its events.jsonl rollup in
    # this one -- the precedence rule spans runs, not just one sync's batch.
    covered_sessions: set[str] = set(watermark.get("covered_sessions") or [])
    totals: dict[tuple[str, str], dict] = {
        tuple(key.split("::", 1)): value for key, value in (watermark.get("totals") or {}).items()
    }
    max_id = after_id

    with ReadonlyCopy(db_path) as conn:
        if conn is None:
            return records, context_records, covered_sessions, totals
        rows = _session_store_rows(conn, after_id)
        prev_timestamp = ""
        for row in rows:
            max_id = max(max_id, row["id"] or 0)
            session_id = row["session_id"]
            if not session_id:
                continue
            covered_sessions.add(session_id)

            raw_created_at = row["created_at"]
            timestamp = (
                parse_timestamp(raw_created_at)
                or (parse_timestamp(prev_timestamp) if prev_timestamp else None)
                or parse_timestamp(row["session_created_at"])
            )
            if timestamp is None:
                continue
            prev_timestamp = raw_created_at or prev_timestamp

            model = row["model"] or "unknown"
            cache_read = int(row["cache_read_tokens"] or 0)
            cache_write = int(row["cache_write_tokens"] or 0)
            reasoning = int(row["reasoning_tokens"] or 0)
            # input_tokens is cache-INCLUSIVE; emit the uncached remainder,
            # floored at 0 (a schema that ever reports it non-inclusively
            # must not go negative).
            input_tokens = max(0, int(row["input_tokens"] or 0) - cache_read - cache_write)
            initiator = _row_get(row, "initiator")
            # A compaction row's output has no assistant.message anywhere in
            # events.jsonl to own it -- this row is the only place it can be
            # counted (docs/providers/copilot.md's session-store section).
            output_tokens = (
                int(_row_get(row, "output_tokens", 0) or 0) if initiator == "compaction" else 0
            )

            totals_key = (session_id, model)
            bucket = totals.setdefault(
                totals_key, {"input": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}
            )
            bucket["input"] += input_tokens
            bucket["cache_read"] += cache_read
            bucket["cache_write"] += cache_write
            bucket["reasoning"] += reasoning

            if (
                input_tokens == 0
                and cache_read == 0
                and cache_write == 0
                and reasoning == 0
                and output_tokens == 0
            ):
                continue

            content_hash = hashlib.sha256(
                f"{raw_created_at}|{row['input_tokens']}|{cache_read}|{cache_write}|"
                f"{reasoning}|{model}".encode()
            ).hexdigest()[:16]
            records.append(
                make_log_record(
                    event_name="copilot_chat.api_request",
                    session_id=session_id,
                    model=model,
                    provider=provider_for_model(model),
                    request_id=f"copilot-store:{session_id}:{row['id']}:{content_hash}",
                    timestamp=timestamp,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_write,
                    reasoning_tokens=reasoning,
                )
            )

            repository = row["repository"]
            if repository:
                context_records.append(
                    make_session_context_record(
                        session_id=session_id,
                        tool="copilot",
                        repo_remote=repository,
                        timestamp=timestamp,
                    )
                )

    if not dry_run:
        save_watermark(
            "copilot-session-store",
            {
                "db_mtime_ms": identity["mtime_ms"],
                "db_size": identity["size"],
                "max_id_seen": max_id,
                "covered_sessions": sorted(covered_sessions),
                "totals": {f"{sid}::{model}": value for (sid, model), value in totals.items()},
            },
        )
    return records, context_records, covered_sessions, totals


# ---------------------------------------------------------------------------
# Copilot VS Code OTel store, agent-traces.db (stage 5a)
# ---------------------------------------------------------------------------

_VSCODE_VARIANTS = ("Code", "Code - Insiders", "VSCodium")


def _vscode_home() -> Path:
    # Not documented for end users -- it exists so a test (or an operator
    # running the reader against a mounted/exported profile) can point every
    # VS Code discovery path somewhere other than the real machine's home
    # directory in one place, rather than one override per variant/OS.
    override = os.environ.get("TOKENOMICS_COPILOT_VSCODE_HOME")
    return Path(override) if override else Path.home()


def _vscode_global_storage_dirs() -> list[Path]:
    home = _vscode_home()
    system = platform.system()
    dirs = []
    for variant in _VSCODE_VARIANTS:
        if system == "Darwin":
            dirs.append(
                home / "Library" / "Application Support" / variant / "User" / "globalStorage"
            )
        elif system == "Windows":
            appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
            dirs.append(appdata / variant / "User" / "globalStorage")
        else:
            dirs.append(home / ".config" / variant / "User" / "globalStorage")
    return dirs


def _vscode_workspace_storage_dirs() -> list[Path]:
    return [d.parent / "workspaceStorage" for d in _vscode_global_storage_dirs()]


# ---------------------------------------------------------------------------
# Copilot OTLP-vs-reader precedence
# ---------------------------------------------------------------------------
# CodeBurn's answer to *intra-source* overlap (OTel over chat sessions, chat
# sessions over transcripts -- see "Precedence and dedup" in
# docs/local-readers.md) is that a richer source disables a weaker one
# entirely rather than trying to dedupe across them. The same request also
# reaches Tokenomics under two different `request_id`s when Copilot's first-party
# OTLP export (backend/onboarding/agents/copilot.py's "managed-settings",
# "shell" and "vscode-settings" snippets) is configured on a machine that
# also runs this reader -- ReplacingMergeTree cannot collapse that, because
# the ids never match in the first place. This ports the same stance across
# that boundary: OTLP export configured -> every Copilot source below stands
# down. This is a client-side, config-file check, not a fuzzy server-side
# guess (CLAUDE.md: "we never guess") -- it reads the exact files the
# onboarding snippets tell a developer or admin to write, defensively (a
# missing file, a missing key, or JSON that doesn't even parse all read as
# "not configured"), and it never reads or logs a header, a bearer token, or
# any other secret value while doing it.

COPILOT_OTLP_SKIP_REASON = "skipped (OTLP export active -- avoiding double count)"


def _read_json_object(path: Path) -> dict:
    """A detector, not a config loader: a missing file, a permission error,
    or JSON that fails to parse must never be mistaken for "configured", and
    must never raise -- this feeds `--status`/`--dry-run`/`--sync`, all of
    which have to exit 0 no matter what is sitting in these files."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def copilot_managed_settings_path() -> Path:
    # backend/onboarding/agents/copilot.py's "managed-settings" snippet
    # (`_managed_settings()`) has no Django-served download endpoint, same
    # as this reader itself -- it is assumed already deployed to a
    # concrete, documented path. This follows the same `~/.copilot/`
    # convention as the CLI's own session-store.db and config.json rather
    # than inventing a new directory for it.
    override = os.environ.get("TOKENOMICS_COPILOT_MANAGED_SETTINGS")
    return Path(override) if override else Path.home() / ".copilot" / "managed-settings.json"


def copilot_cli_config_path() -> Path:
    # The Copilot CLI's own settings file -- also where CodeBurn's quota
    # lookup reads a GitHub token from, per its docs/providers/copilot.md.
    # The on-disk landing spot for the "shell" snippet's exported
    # COPILOT_OTEL_ENABLED / OTEL_EXPORTER_OTLP_* env vars once the CLI has
    # picked them up and persisted them.
    override = os.environ.get("TOKENOMICS_COPILOT_CONFIG_JSON")
    return Path(override) if override else Path.home() / ".copilot" / "config.json"


def _vscode_settings_paths() -> list[Path]:
    return [d.parent / "settings.json" for d in _vscode_global_storage_dirs()]


def _managed_settings_signal(path: Path) -> str | None:
    telemetry = _read_json_object(path).get("telemetry")
    if (
        isinstance(telemetry, dict)
        and telemetry.get("enabled") is True
        and telemetry.get("endpoint")
    ):
        return f"managed-settings ({path})"
    return None


def _cli_config_signal(path: Path) -> str | None:
    config = _read_json_object(path)
    otel = config.get("otel")
    if isinstance(otel, dict) and otel.get("enabled") is True and otel.get("endpoint"):
        return f"CLI config ({path})"
    enabled = config.get("COPILOT_OTEL_ENABLED")
    endpoint = config.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    enabled_truthy = enabled is True or (
        isinstance(enabled, str) and enabled.strip().lower() == "true"
    )
    if enabled_truthy and endpoint:
        return f"CLI config ({path})"
    return None


def _vscode_settings_signal() -> str | None:
    for path in _vscode_settings_paths():
        settings = _read_json_object(path)
        if settings.get("github.copilot.chat.otel.enabled") is True and settings.get(
            "github.copilot.chat.otel.otlpEndpoint"
        ):
            return f"VS Code settings ({path})"
    return None


def copilot_otlp_signals() -> list[str]:
    """Every configured-OTLP signal found on this machine, human-readable
    and file-path-carrying for `--status`/the override warning -- never a
    header, a bearer token, or any other secret value from these files."""
    signals = []
    managed = _managed_settings_signal(copilot_managed_settings_path())
    if managed:
        signals.append(managed)
    cli = _cli_config_signal(copilot_cli_config_path())
    if cli:
        signals.append(cli)
    vscode = _vscode_settings_signal()
    if vscode:
        signals.append(vscode)
    # The "shell" onboarding snippet is a profile export, not a file this
    # reader can inspect -- so also check this process's own environment.
    # A cron-invoked sync does not inherit a login profile, which is a real
    # residual gap; docs/local-readers.md states it rather than hiding it.
    if os.environ.get("COPILOT_OTEL_ENABLED", "").lower() in (
        "1",
        "true",
        "yes",
    ) and os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        signals.append("shell env (COPILOT_OTEL_ENABLED + OTEL_EXPORTER_OTLP_ENDPOINT)")
    return signals


def copilot_precedence(*, copilot_anyway: bool) -> tuple[bool, list[str]]:
    """Returns `(skip, signals)`. `signals` is always the true detection
    result, even under `--copilot-anyway`, so a caller can still warn about
    exactly what it is choosing to override."""
    signals = copilot_otlp_signals()
    if copilot_anyway:
        if signals:
            print(
                "WARNING: --copilot-anyway is forcing every Copilot local-reader "
                "source ON even though OTLP export looks configured on this "
                f"machine ({'; '.join(signals)}). This WILL double-count Copilot "
                "spend if both paths reach Tokenomics -- diagnostic use only."
            )
        return False, signals
    return bool(signals), signals


def copilot_otel_db_path() -> Path | None:
    override = os.environ.get("TOKENOMICS_COPILOT_OTEL_DB")
    if override:
        path = Path(override)
        return path if path.exists() else None
    for global_dir in _vscode_global_storage_dirs():
        candidate = global_dir / "github.copilot-chat" / "agent-traces.db"
        if candidate.exists():
            return candidate
    return None


def _otel_span_attributes(conn: sqlite3.Connection, span_id: str) -> dict[str, str]:
    try:
        rows = conn.execute(
            "SELECT key, value FROM span_attributes WHERE span_id = ?", (span_id,)
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {row["key"]: row["value"] for row in rows if row["key"] and row["value"] is not None}


def sync_copilot_otel(*, dry_run: bool) -> tuple[list[dict], list[dict], bool]:
    """Returns (log records, session-context records, whether a store was
    found at all) -- the last gates whether `sync_copilot_chatsessions` runs
    (docs/providers/copilot.md: "OTel is preferred when present")."""
    db_path = copilot_otel_db_path()
    if db_path is None:
        return [], [], False

    watermark = load_watermark("copilot-otel")
    identity = stat_identity(db_path)
    if _db_replaced(watermark, identity):
        watermark = {}
    after_ms = int(watermark.get("max_start_time_ms", 0) or 0)

    records: list[dict] = []
    context_records: list[dict] = []
    max_ms = after_ms

    with ReadonlyCopy(db_path) as conn:
        if conn is None:
            return records, context_records, True
        try:
            rows = conn.execute(
                "SELECT span_id, trace_id, start_time_ms, response_model FROM spans "
                "WHERE operation_name = 'chat' AND start_time_ms > ? "
                "ORDER BY start_time_ms ASC LIMIT ?",
                (after_ms, MAX_ROWS_PER_SOURCE),
            ).fetchall()
        except sqlite3.Error:
            return records, context_records, True

        for row in rows:
            max_ms = max(max_ms, row["start_time_ms"] or 0)
            attrs = _otel_span_attributes(conn, row["span_id"])
            conversation_id = attrs.get("gen_ai.conversation.id")
            if not conversation_id:
                continue
            input_tokens = int(float(attrs.get("gen_ai.usage.input_tokens", 0) or 0))
            output_tokens = int(float(attrs.get("gen_ai.usage.output_tokens", 0) or 0))
            if input_tokens == 0 and output_tokens == 0:
                continue
            cache_read = int(float(attrs.get("gen_ai.usage.cache_read.input_tokens", 0) or 0))
            cache_creation = int(
                float(attrs.get("gen_ai.usage.cache_creation.input_tokens", 0) or 0)
            )
            model = (
                attrs.get("gen_ai.response.model")
                or attrs.get("gen_ai.request.model")
                or row["response_model"]
                or "unknown"
            )
            timestamp = parse_timestamp(row["start_time_ms"]) or now_epoch()

            records.append(
                make_log_record(
                    event_name="copilot_chat.api_request",
                    session_id=conversation_id,
                    model=model,
                    provider=provider_for_model(model),
                    request_id=f"copilot-otel:{row['span_id']}",
                    timestamp=timestamp,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_creation,
                )
            )

            repository = attrs.get("github.copilot.git.repository")
            if repository:
                context_records.append(
                    make_session_context_record(
                        session_id=conversation_id,
                        tool="copilot",
                        repo_remote=repository,
                        timestamp=timestamp,
                    )
                )

    if not dry_run:
        save_watermark(
            "copilot-otel",
            {
                "db_mtime_ms": identity["mtime_ms"],
                "db_size": identity["size"],
                "max_start_time_ms": max_ms,
            },
        )
    return records, context_records, True


# ---------------------------------------------------------------------------
# Copilot events.jsonl -- legacy CLI legs and workspace transcripts (5b)
#
# Both share one event vocabulary (`session.start`, `session.model_change`,
# `assistant.message`, and -- CLI only -- `session.shutdown`); the shutdown
# rollup is what makes a "leg" (docs/providers/copilot.md's session-store
# section) meaningful, so `is_transcript` only changes what the file is
# allowed to contribute, never how an event is read.
# ---------------------------------------------------------------------------

_SHUTDOWN_FIELDS = ("input", "output", "cache_read", "cache_write", "reasoning")
_SHUTDOWN_USAGE_KEYS = {
    "input": "inputTokens",
    "output": "outputTokens",
    "cache_read": "cacheReadTokens",
    "cache_write": "cacheWriteTokens",
    "reasoning": "reasoningTokens",
}


def copilot_session_state_dir() -> Path:
    override = os.environ.get("TOKENOMICS_COPILOT_SESSION_STATE_DIR")
    if override:
        return Path(override)
    return Path.home() / ".copilot" / "session-state"


def _parse_copilot_jsonl(
    lines: list[str], *, session_id: str, is_transcript: bool
) -> tuple[list[dict], dict[str, dict]]:
    """Returns (per-turn records, cumulative shutdown usage by model).

    The cumulative dict is the caller's to reconcile against session-store
    coverage and turn into leg deltas / residuals -- kept out of this
    function so it stays a pure per-file parse, testable without a store.
    """
    records: list[dict] = []
    shutdown_cumulative: dict[str, dict] = {}
    current_model = ""
    last_event_ts = ""

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue

        event_type = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        ts = event.get("timestamp")
        if isinstance(ts, str) and ts:
            last_event_ts = ts

        if event_type == "session.start":
            if not is_transcript:
                current_model = data.get("selectedModel") or current_model
            continue
        if event_type == "session.model_change":
            current_model = data.get("newModel") or current_model
            continue
        if event_type == "assistant.message":
            output_tokens = int(data.get("outputTokens") or 0)
            model = data.get("model") or current_model
            if model:
                current_model = model
            if not is_transcript and output_tokens == 0:
                continue
            if output_tokens == 0:
                # Legacy transcripts carry no reply text in this shared
                # vocabulary to estimate from -- see docs/local-readers.md's
                # deviation note. Fabricating a count with nothing behind it
                # would be worse than dropping the row.
                continue
            message_id = data.get("messageId") or f"msg-{len(records)}"
            provider = _provider_from_tool_requests(data.get("toolRequests"))
            timestamp = parse_timestamp(ts) or parse_timestamp(last_event_ts) or now_epoch()
            records.append(
                make_log_record(
                    event_name="copilot_chat.api_request",
                    session_id=session_id,
                    model=model or "",
                    provider=provider or provider_for_model(model or ""),
                    request_id=f"copilot:{session_id}:{message_id}",
                    timestamp=timestamp,
                    output_tokens=output_tokens,
                )
            )
            continue
        if event_type == "session.shutdown" and not is_transcript:
            model_metrics = data.get("modelMetrics")
            if not isinstance(model_metrics, dict):
                continue
            for model, metrics in model_metrics.items():
                if not model or not isinstance(metrics, dict):
                    continue
                usage = metrics.get("usage")
                if not isinstance(usage, dict):
                    continue
                cumulative = {
                    field: int(usage.get(key) or 0) for field, key in _SHUTDOWN_USAGE_KEYS.items()
                }
                shutdown_cumulative[model] = cumulative
            continue
        # Everything else (subagent.*, user.message, compaction events) is
        # metadata this reader does not bill on.

    return records, shutdown_cumulative


def _shutdown_leg_records(
    session_id: str,
    leg_lines: list[str],
    *,
    store_covered: set[str],
    store_totals: dict[tuple[str, str], dict],
) -> tuple[list[dict], dict[str, dict]]:
    """Cumulative-rollup-to-per-leg-delta arithmetic, ported from
    `cursor.ts`'s Copilot sibling (`copilot.ts`'s `session.shutdown` branch).

    Every `session.shutdown` line in the file is cumulative since the
    session started; each is diffed against the previous one seen for that
    model to get that leg's own usage. A cumulative total BELOW the previous
    one means the CLI reset its counters (an in-session compaction is the
    confirmed trigger) -- diffed from zero rather than clamped to nothing.
    """
    records: list[dict] = []
    prev_cumulative: dict[str, dict] = {}
    leg_count: dict[str, int] = {}
    timestamp = now_epoch()

    for line in leg_lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "session.shutdown":
            continue
        ts = event.get("timestamp")
        if isinstance(ts, str) and ts:
            parsed = parse_timestamp(ts)
            if parsed:
                timestamp = parsed
        data = event.get("data")
        model_metrics = data.get("modelMetrics") if isinstance(data, dict) else None
        if not isinstance(model_metrics, dict):
            continue

        for model, metrics in model_metrics.items():
            if not model or not isinstance(metrics, dict):
                continue
            usage = metrics.get("usage")
            if not isinstance(usage, dict):
                continue
            cumulative = {
                field: int(usage.get(key) or 0) for field, key in _SHUTDOWN_USAGE_KEYS.items()
            }
            prev = prev_cumulative.get(model)
            if prev is not None and cumulative["input"] < prev["input"]:
                prev = None  # a reset: this leg's usage is measured from zero
            prev_cumulative[model] = cumulative
            n = leg_count.get(model, 0) + 1
            leg_count[model] = n

            delta = {
                field: max(0, cumulative[field] - (prev or {}).get(field, 0))
                for field in _SHUTDOWN_FIELDS
            }
            cache_read = delta["cache_read"]
            cache_write = delta["cache_write"]
            input_tokens = max(0, delta["input"] - cache_read - cache_write)
            reasoning = delta["reasoning"]
            if input_tokens == 0 and cache_read == 0 and cache_write == 0 and reasoning == 0:
                continue

            if session_id in store_covered:
                # Session-store rows are authoritative for this (session,
                # model) pair -- see docs/providers/copilot.md. Rather than
                # double-count, this leg contributes nothing directly; the
                # residual (whatever the FINAL cumulative total carries
                # beyond what the store's own rows sum to) is emitted once,
                # below, after every leg has been folded into
                # `prev_cumulative`.
                continue

            records.append(
                make_log_record(
                    event_name="copilot_chat.api_request",
                    session_id=session_id,
                    model=model,
                    provider=provider_for_model(model),
                    request_id=f"copilot:{session_id}:shutdown:{model}:{n}",
                    timestamp=timestamp,
                    input_tokens=input_tokens,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_write,
                    reasoning_tokens=reasoning,
                )
            )

    if session_id in store_covered:
        # One residual per model: the session's whole-file rollup total
        # (its last cumulative reading) minus what the store's own rows
        # already covered for that (session, model) pair, floored at 0.
        # Coarser than CodeBurn's per-leg, compaction-anchored interval
        # subtraction (see docs/local-readers.md's deviation note), but
        # never double-counts and never claims more than the rollup ever
        # reported.
        for model, cumulative in prev_cumulative.items():
            store = store_totals.get((session_id, model), {})
            # Both sides have to be in the same (uncached) currency before
            # subtracting: `cumulative["input"]` is still cache-inclusive
            # (straight from the rollup's own usage block), while
            # `store["input"]` is already the uncached remainder
            # `sync_copilot_session_store` computed. Comparing them
            # directly -- the bug this comment replaces -- double-counted
            # the cache components out of the residual's input figure.
            cache_read = max(0, cumulative["cache_read"] - store.get("cache_read", 0))
            cache_write = max(0, cumulative["cache_write"] - store.get("cache_write", 0))
            reasoning = max(0, cumulative["reasoning"] - store.get("reasoning", 0))
            cumulative_uncached_input = max(
                0, cumulative["input"] - cumulative["cache_read"] - cumulative["cache_write"]
            )
            input_tokens = max(0, cumulative_uncached_input - store.get("input", 0))
            if input_tokens == 0 and cache_read == 0 and cache_write == 0 and reasoning == 0:
                continue
            records.append(
                make_log_record(
                    event_name="copilot_chat.api_request",
                    session_id=session_id,
                    model=model,
                    provider=provider_for_model(model),
                    request_id=f"copilot:{session_id}:shutdown-residual:{model}:0",
                    timestamp=timestamp,
                    input_tokens=input_tokens,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_write,
                    reasoning_tokens=reasoning,
                )
            )

    return records, prev_cumulative


def sync_copilot_jsonl(
    *, dry_run: bool, store_covered: set[str], store_totals: dict[tuple[str, str], dict]
) -> list[dict]:
    state_dir = copilot_session_state_dir()
    if not state_dir.is_dir():
        return []

    watermark = load_watermark("copilot-jsonl")
    synced = dict(watermark.get("synced") or {})
    now = now_epoch()
    records: list[dict] = []

    try:
        session_dirs = sorted(state_dir.iterdir())
    except OSError:
        return []

    for session_dir in session_dirs:
        events_path = session_dir / "events.jsonl"
        if not events_path.is_file():
            continue
        session_id = session_dir.name
        try:
            mtime = events_path.stat().st_mtime
        except OSError:
            continue
        # A 24h quiet window: reconciliation against session-store rows is
        # only complete once every row for the session has landed, and a
        # shrunk residual could never retract a larger value already sent.
        if now - mtime < QUIET_WINDOW_SECONDS:
            continue
        if synced.get(session_id) == mtime:
            continue  # unchanged since the last successful sync

        try:
            lines = events_path.read_text(errors="replace").splitlines()
        except OSError:
            continue

        turn_records, _ = _parse_copilot_jsonl(lines, session_id=session_id, is_transcript=False)
        shutdown_records, _ = _shutdown_leg_records(
            session_id, lines, store_covered=store_covered, store_totals=store_totals
        )
        records.extend(turn_records)
        records.extend(shutdown_records)
        synced[session_id] = mtime

    if not dry_run:
        save_watermark("copilot-jsonl", {"synced": synced})
    return records


# ---------------------------------------------------------------------------
# Copilot VS Code chat sessions -- delta-journal replay (stage 5b)
#
# `chatSessions/*.jsonl` and `emptyWindowChatSessions/*.jsonl` are not plain
# JSON: each line is a journal entry (kind 0 sets the root, kind 1 sets a
# value at a path, kind 2 appends items to an array at a path) that has to be
# replayed in order to reconstruct the session document. Ported from
# `copilot.ts`'s `replayChatSessionJournal`.
# ---------------------------------------------------------------------------

_FORBIDDEN_CHAT_JOURNAL_KEYS = frozenset({"__proto__", "constructor", "prototype"})


def _chat_journal_path(raw: object, fallback: list | None = None) -> list | None:
    value = raw if raw is not None else fallback
    if not isinstance(value, list):
        return None
    path: list = []
    for segment in value:
        if isinstance(segment, bool):
            return None
        if isinstance(segment, int):
            if segment < 0:
                return None
            path.append(segment)
        elif isinstance(segment, str):
            if segment in _FORBIDDEN_CHAT_JOURNAL_KEYS:
                return None
            path.append(segment)
        else:
            return None
    return path


def _replay_get(container: object, segment: object) -> object:
    if isinstance(container, list):
        return container[segment] if isinstance(segment, int) and segment < len(container) else None
    if isinstance(container, dict):
        return container.get(segment)
    return None


def _replay_set(container: object, segment: object, value: object) -> None:
    if isinstance(container, list) and isinstance(segment, int):
        while len(container) <= segment:
            container.append(None)
        container[segment] = value
    elif isinstance(container, dict):
        container[segment] = value


def _ensure_replay_parent(root: object, path: list) -> object:
    current = root
    for index in range(len(path) - 1):
        segment = path[index]
        next_segment = path[index + 1]
        child = _replay_get(current, segment)
        if not isinstance(child, (list, dict)):
            created: object = [] if isinstance(next_segment, int) else {}
            _replay_set(current, segment, created)
            current = created
        else:
            current = child
    return current


def _apply_chat_journal_set(root: object, path: list, value: object) -> object:
    if not path:
        return value
    working = root if isinstance(root, (list, dict)) else {}
    parent = _ensure_replay_parent(working, path)
    _replay_set(parent, path[-1], value)
    return working


def _apply_chat_journal_append(root: object, path: list, items: list) -> object:
    working = root if isinstance(root, (list, dict)) else {}
    if not path:
        if isinstance(working, list):
            working.extend(items)
        return working
    parent = _ensure_replay_parent(working, path)
    last = path[-1]
    target = _replay_get(parent, last)
    if not isinstance(target, list):
        target = []
        _replay_set(parent, last, target)
    target.extend(items)
    return working


def replay_chat_session_journal(content: str) -> object:
    root: object = {}
    for line in content.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == 0:
            root = entry.get("v")
            continue
        if kind == 1:
            path = _chat_journal_path(entry.get("k"))
            if path is None:
                continue
            root = _apply_chat_journal_set(root, path, entry.get("v"))
            continue
        if kind == 2:
            has_path = "k" in entry
            path = _chat_journal_path(entry.get("k") if has_path else None, ["requests"])
            items = entry.get("v") if isinstance(entry.get("v"), list) else []
            if path is None:
                continue
            root = _apply_chat_journal_append(root, path, items)
    return root


def _discover_chatsession_files() -> list[Path]:
    files: list[Path] = []
    for ws_root in _vscode_workspace_storage_dirs():
        if not ws_root.is_dir():
            continue
        try:
            hash_dirs = list(ws_root.iterdir())
        except OSError:
            continue
        for hash_dir in hash_dirs:
            chat_dir = hash_dir / "chatSessions"
            if not chat_dir.is_dir():
                continue
            try:
                files.extend(p for p in chat_dir.iterdir() if p.suffix == ".jsonl")
            except OSError:
                continue
    for global_dir in _vscode_global_storage_dirs():
        empty_dir = global_dir / "emptyWindowChatSessions"
        if not empty_dir.is_dir():
            continue
        try:
            files.extend(p for p in empty_dir.iterdir() if p.suffix == ".jsonl")
        except OSError:
            continue
    return files


def sync_copilot_chatsessions(*, dry_run: bool) -> list[dict]:
    """Only called when `sync_copilot_otel` found no store -- OTel carries
    the same turns with fuller token counts (docs/providers/copilot.md)."""
    watermark = load_watermark("copilot-chatsessions")
    seen_files = dict(watermark.get("files") or {})
    records: list[dict] = []

    for path in _discover_chatsession_files():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        key = str(path)
        if seen_files.get(key) == mtime:
            continue
        try:
            content = path.read_text(errors="replace")
        except OSError:
            continue

        root = replay_chat_session_journal(content)
        if not isinstance(root, dict):
            seen_files[key] = mtime
            continue
        session_id = root.get("sessionId") or path.stem
        requests = root.get("requests")
        if not isinstance(requests, list):
            requests = []
        session_created = parse_timestamp(root.get("creationDate"))

        for index, raw_request in enumerate(requests):
            if not isinstance(raw_request, dict):
                continue
            result = raw_request.get("result")
            metadata = result.get("metadata") if isinstance(result, dict) else None
            if not isinstance(metadata, dict):
                metadata = {}
            input_tokens = int(metadata.get("promptTokens") or 0)
            output_tokens = int(
                metadata.get("outputTokens") or raw_request.get("completionTokens") or 0
            )
            if input_tokens == 0 and output_tokens == 0:
                continue
            request_id = raw_request.get("requestId") or f"request-{index}"
            model = metadata.get("modelId") or raw_request.get("modelId") or ""
            timestamp = (
                parse_timestamp(raw_request.get("timestamp")) or session_created or now_epoch()
            )
            records.append(
                make_log_record(
                    event_name="copilot_chat.api_request",
                    session_id=session_id,
                    model=model,
                    provider=provider_for_model(model),
                    request_id=f"copilot-chatsession:{session_id}:{request_id}",
                    timestamp=timestamp,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
            )
        seen_files[key] = mtime

    if not dry_run:
        save_watermark("copilot-chatsessions", {"files": seen_files})
    return records


# ---------------------------------------------------------------------------
# Copilot workspace transcripts (stage 5b)
# ---------------------------------------------------------------------------


def _hashes_with_chatsessions() -> set[str]:
    hashes: set[str] = set()
    for ws_root in _vscode_workspace_storage_dirs():
        if not ws_root.is_dir():
            continue
        try:
            hash_dirs = list(ws_root.iterdir())
        except OSError:
            continue
        for hash_dir in hash_dirs:
            chat_dir = hash_dir / "chatSessions"
            try:
                if chat_dir.is_dir() and any(p.suffix == ".jsonl" for p in chat_dir.iterdir()):
                    hashes.add(hash_dir.name)
            except OSError:
                continue
    return hashes


def sync_copilot_transcripts(*, dry_run: bool) -> list[dict]:
    skip_hashes = _hashes_with_chatsessions()
    watermark = load_watermark("copilot-transcripts")
    seen_files = dict(watermark.get("files") or {})
    records: list[dict] = []

    for ws_root in _vscode_workspace_storage_dirs():
        if not ws_root.is_dir():
            continue
        try:
            hash_dirs = list(ws_root.iterdir())
        except OSError:
            continue
        for hash_dir in hash_dirs:
            if hash_dir.name in skip_hashes:
                continue
            transcripts_dir = hash_dir / "GitHub.copilot-chat" / "transcripts"
            if not transcripts_dir.is_dir():
                continue
            try:
                files = [p for p in transcripts_dir.iterdir() if p.suffix == ".jsonl"]
            except OSError:
                continue
            for path in files:
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                key = str(path)
                if seen_files.get(key) == mtime:
                    continue
                try:
                    lines = path.read_text(errors="replace").splitlines()
                except OSError:
                    continue
                session_id = path.stem
                turn_records, _ = _parse_copilot_jsonl(
                    lines, session_id=session_id, is_transcript=True
                )
                records.extend(turn_records)
                seen_files[key] = mtime

    if not dry_run:
        save_watermark("copilot-transcripts", {"files": seen_files})
    return records


# ---------------------------------------------------------------------------
# Copilot JetBrains IDEs (stage 5c, opt-in --jetbrains)
#
# The JetBrains plugin writes one Nitrite (H2 MVStore) `.db` per session
# store: Java-serialized documents, no per-turn API. CodeBurn's own approach
# -- read the file as latin-1 bytes (byte-offset-stable, lossless for this
# purpose) and scan for the record markers structurally, no deserializer, no
# new dependency -- is ported here verbatim in spirit, simplified in scope:
# this reader groups turns per store file rather than per conversation GUID
# inside a file (see docs/local-readers.md's deviation note), and reads only
# the modern `__first__`/Subgraph blob shape, not the pre-1.6 outer-document
# fallback CodeBurn also carries.
# ---------------------------------------------------------------------------

_JETBRAINS_MODEL_TOKENS = (
    "claude-opus-4.5",
    "claude-opus-4.1",
    "claude-opus-4",
    "claude-sonnet-4.5",
    "claude-sonnet-4",
    "gpt-5.3-codex",
    "gpt-5.3",
    "gpt-5.2",
    "gpt-5.1",
    "gpt-5-mini",
    "gpt-5",
    "gpt-4.1-mini",
    "gpt-4.1-nano",
    "gpt-4.1",
    "gpt-4o-mini",
    "gpt-4o",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "o3-mini",
    "o4-mini",
    "o3",
)
_JETBRAINS_KINDS = ("chat-agent-sessions", "chat-sessions", "chat-edit-sessions")
_JETBRAINS_SCAN_WINDOW = 200_000


def _jetbrains_normalize_model(token: str) -> str:
    # Claude names use dots on disk (claude-opus-4.5) but dashes in the price
    # book (claude-opus-4-5); GPT/Gemini names are kept verbatim.
    return token.replace(".", "-") if token.startswith("claude-") else token


def _jetbrains_find_model(raw: str) -> str:
    for token in _JETBRAINS_MODEL_TOKENS:
        if token in raw:
            return _jetbrains_normalize_model(token)
    return ""


def jetbrains_root() -> Path:
    override = os.environ.get("TOKENOMICS_COPILOT_JETBRAINS_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "github-copilot"
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(local) / "github-copilot"
    return Path.home() / ".config" / "github-copilot"


def _discover_jetbrains_dbs() -> list[Path]:
    root = jetbrains_root()
    if not root.is_dir():
        return []
    dbs: list[Path] = []
    try:
        ide_dirs = list(root.iterdir())
    except OSError:
        return []
    for ide_dir in ide_dirs:
        if not ide_dir.is_dir():
            continue
        for kind in _JETBRAINS_KINDS:
            kind_dir = ide_dir / kind
            if not kind_dir.is_dir():
                continue
            try:
                store_dirs = list(kind_dir.iterdir())
            except OSError:
                continue
            for store_dir in store_dirs:
                if not store_dir.is_dir():
                    continue
                try:
                    dbs.extend(
                        f
                        for f in store_dir.iterdir()
                        if f.name.startswith("copilot-") and f.name.endswith("-nitrite.db")
                    )
                except OSError:
                    continue
    return dbs


def _find_all(haystack: str, needle: str):
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            return
        yield idx
        start = idx + 1


def _extract_record_strings(s: str, marker: str, data_key: str, field: str) -> list[str]:
    """Structural reader ported from `copilot.ts`'s `extractRecordStrings`:
    for every `marker` in `s`, find the following `data_key` string literal
    (a one-level-escaped JSON document), read it honouring backslash
    escaping (never a greedy regex, so the payload's own quotes cannot
    truncate it), and collect `doc[field]` when it decodes to a non-empty
    string.
    """
    texts: list[str] = []
    seen: set[str] = set()
    for marker_idx in _find_all(s, marker):
        data_idx = s.find(data_key, marker_idx)
        if data_idx == -1 or data_idx - marker_idx > 200:
            continue
        start = data_idx + len(data_key)
        i = start
        n = len(s)
        while i < n:
            if s[i] != '"':
                i += 1
                continue
            backslashes = 0
            j = i - 1
            while j >= start and s[j] == "\\":
                backslashes += 1
                j -= 1
            if backslashes % 2 == 0:
                break
            i += 1
        literal = s[start:i]
        try:
            inner = json.loads('"' + literal + '"')
            doc = json.loads(inner) if isinstance(inner, str) else None
        except (ValueError, TypeError):
            continue
        if not isinstance(doc, dict):
            continue
        text = doc.get(field)
        if isinstance(text, str) and text and text not in seen:
            seen.add(text)
            texts.append(text)
    return texts


def _extract_jetbrains_response_text(blob: str) -> str:
    """Ported from `copilot.ts`'s `extractResponseText`: unescape the blob
    one level at a time until the record markers appear bare, then read
    structurally. Mode is decided by the PRESENCE of a AgentRound record
    (agent/plan mode), never by whether it yielded a reply -- an agent turn
    with an empty reply must not fall back to the Markdown record, which in
    agent mode holds the user's own prompt, not the assistant's output.
    """
    s = blob
    for _ in range(8):
        is_agent_mode = '"type":"AgentRound"' in s
        if is_agent_mode or '"type":"Markdown"' in s:
            marker = '"type":"AgentRound"' if is_agent_mode else '"type":"Markdown"'
            field = "reply" if is_agent_mode else "text"
            decoded = _extract_record_strings(s, marker, '"data":"', field)
            joined = "\n".join(decoded).strip()
            if not joined:
                return ""
            try:
                return joined.encode("latin-1").decode("utf-8")
            except (UnicodeDecodeError, UnicodeEncodeError):
                return joined
        next_s = re.sub(r'\\([\\"])', r"\1", s)
        if next_s == s:
            break
        s = next_s
    return ""


def sync_copilot_jetbrains(*, dry_run: bool) -> list[dict]:
    watermark = load_watermark("copilot-jetbrains")
    seen_files = dict(watermark.get("files") or {})
    records: list[dict] = []

    for db_path in _discover_jetbrains_dbs():
        try:
            mtime = db_path.stat().st_mtime
        except OSError:
            continue
        key = str(db_path)
        if seen_files.get(key) == mtime:
            continue
        try:
            raw = db_path.read_bytes().decode("latin-1")
        except OSError:
            continue

        # One conversation per store file (see the module docstring's
        # deviation note) -- `storeId` is the parent directory name.
        conversation_id = db_path.parent.name
        turn_index = 0
        marker_indices = list(_find_all(raw, '"__first__"'))
        for position, marker_idx in enumerate(marker_indices):
            # Bounded by the NEXT turn's marker, not just a fixed cap: a
            # window that runs past it would re-scan the next blob's own
            # AgentRound/Markdown records too, merging a later turn's reply
            # into this one's char count (found by tracing a two-turn
            # fixture through this function by hand).
            next_marker = (
                marker_indices[position + 1] if position + 1 < len(marker_indices) else None
            )
            window_end = (
                min(next_marker, marker_idx + _JETBRAINS_SCAN_WINDOW)
                if next_marker
                else marker_idx + _JETBRAINS_SCAN_WINDOW
            )
            window = raw[marker_idx:window_end]
            text = _extract_jetbrains_response_text(window)
            if not text:
                continue
            output_tokens = estimate_tokens(len(text))
            if output_tokens == 0:
                continue
            model = _jetbrains_find_model(window) or "copilot-jetbrains"
            records.append(
                make_log_record(
                    event_name="copilot_chat.api_request",
                    session_id=conversation_id,
                    model=model,
                    provider=provider_for_model(model),
                    request_id=f"copilot:jb:{conversation_id}:{turn_index}",
                    timestamp=mtime,
                    output_tokens=output_tokens,
                    estimated=True,
                    ts_source="file_mtime",
                )
            )
            turn_index += 1
        seen_files[key] = mtime

    if not dry_run:
        save_watermark("copilot-jetbrains", {"files": seen_files})
    return records


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def run_sync(*, dry_run: bool, jetbrains: bool, copilot_anyway: bool = False) -> dict:
    """Reads every source, spools+uploads what it found (unless `dry_run`),
    and returns a small per-source count summary for `--status`/`--dry-run`
    and for tests.
    """
    summary: dict[str, object] = {}
    cursor_records: list[dict] = []
    copilot_records: list[dict] = []
    context_records: list[dict] = []

    cursor_records.extend(sync_cursor(dry_run=dry_run))
    summary["cursor"] = len(cursor_records)

    skip_copilot, _copilot_signals = copilot_precedence(copilot_anyway=copilot_anyway)

    if skip_copilot:
        # Precedence, not dedup: OTLP export is configured on this machine,
        # so every Copilot source stands down rather than racing the
        # server on a guess. Each source still gets its own row here --
        # "not scanned" is a fact worth reporting, not a silent absence.
        for key in (
            "copilot_session_store",
            "copilot_otel",
            "copilot_jsonl",
            "copilot_chatsessions",
            "copilot_transcripts",
            "copilot_jetbrains",
        ):
            summary[key] = COPILOT_OTLP_SKIP_REASON
    else:
        store_records, store_context, store_covered, store_totals = sync_copilot_session_store(
            dry_run=dry_run
        )
        copilot_records.extend(store_records)
        context_records.extend(store_context)
        summary["copilot_session_store"] = len(store_records)

        otel_records, otel_context, otel_found = sync_copilot_otel(dry_run=dry_run)
        copilot_records.extend(otel_records)
        context_records.extend(otel_context)
        summary["copilot_otel"] = len(otel_records)

        jsonl_records = sync_copilot_jsonl(
            dry_run=dry_run, store_covered=store_covered, store_totals=store_totals
        )
        copilot_records.extend(jsonl_records)
        summary["copilot_jsonl"] = len(jsonl_records)

        if otel_found:
            # Same turns, fuller token counts already in hand -- reading the
            # journal too would double-count under different ids.
            summary["copilot_chatsessions"] = 0
        else:
            chatsession_records = sync_copilot_chatsessions(dry_run=dry_run)
            copilot_records.extend(chatsession_records)
            summary["copilot_chatsessions"] = len(chatsession_records)

        transcript_records = sync_copilot_transcripts(dry_run=dry_run)
        copilot_records.extend(transcript_records)
        summary["copilot_transcripts"] = len(transcript_records)

        if jetbrains:
            jetbrains_records = sync_copilot_jetbrains(dry_run=dry_run)
            copilot_records.extend(jetbrains_records)
            summary["copilot_jetbrains"] = len(jetbrains_records)
        else:
            summary["copilot_jetbrains"] = 0

    if not dry_run:
        for record in cursor_records:
            spool_log_record(SCOPE_CURSOR, record)
        for record in copilot_records:
            spool_log_record(SCOPE_COPILOT, record)
        for record in context_records:
            spool_session_context(record)
        flush_summary = flush_spool()
        summary["uploaded"] = flush_summary["uploaded"]
        summary["requeued"] = flush_summary["requeued"]

    return summary


# ---------------------------------------------------------------------------
# --status
# ---------------------------------------------------------------------------


def print_status(*, copilot_anyway: bool = False) -> None:
    rows = []

    cursor_path = cursor_db_path()
    cursor_wm = load_watermark("cursor")
    rows.append(
        (
            "cursor",
            cursor_path,
            f"max_rowid_seen={cursor_wm.get('max_rowid_seen', 0)}" if cursor_wm else "none",
        )
    )

    skip_copilot, copilot_signals = copilot_precedence(copilot_anyway=copilot_anyway)
    # Every Copilot row below shares one status string when skipped -- the
    # reason has to be visible per source (invariant: measured-but-not-
    # attributed things are rows, hidden things are lies), not a silent gap
    # where a watermark summary used to be.
    copilot_status = COPILOT_OTLP_SKIP_REASON if skip_copilot else None

    store_path = copilot_session_store_path()
    store_wm = load_watermark("copilot-session-store")
    rows.append(
        (
            "copilot session-store",
            store_path,
            copilot_status
            or (f"max_id_seen={store_wm.get('max_id_seen', 0)}" if store_wm else "none"),
        )
    )

    otel_path = copilot_otel_db_path()
    otel_wm = load_watermark("copilot-otel")
    rows.append(
        (
            "copilot otel (agent-traces.db)",
            otel_path or Path("(not found)"),
            copilot_status
            or (f"max_start_time_ms={otel_wm.get('max_start_time_ms', 0)}" if otel_wm else "none"),
        )
    )

    state_dir = copilot_session_state_dir()
    jsonl_wm = load_watermark("copilot-jsonl")
    rows.append(
        (
            "copilot session-state (events.jsonl)",
            state_dir,
            copilot_status
            or (f"synced_sessions={len(jsonl_wm.get('synced', {}))}" if jsonl_wm else "none"),
        )
    )

    chat_wm = load_watermark("copilot-chatsessions")
    rows.append(
        (
            "copilot chat sessions",
            Path("workspaceStorage/*/chatSessions"),
            copilot_status
            or (f"files_seen={len(chat_wm.get('files', {}))}" if chat_wm else "none"),
        )
    )

    transcript_wm = load_watermark("copilot-transcripts")
    rows.append(
        (
            "copilot transcripts",
            Path("workspaceStorage/*/GitHub.copilot-chat/transcripts"),
            copilot_status
            or (f"files_seen={len(transcript_wm.get('files', {}))}" if transcript_wm else "none"),
        )
    )

    jb_root = jetbrains_root()
    jb_wm = load_watermark("copilot-jetbrains")
    rows.append(
        (
            "copilot jetbrains (opt-in --jetbrains)",
            jb_root,
            copilot_status or (f"files_seen={len(jb_wm.get('files', {}))}" if jb_wm else "none"),
        )
    )

    print(f"State dir: {STATE_DIR}")
    print(f"Spool: {SPOOL_PATH} ({'exists' if SPOOL_PATH.exists() else 'empty'})")
    if copilot_signals:
        note = " (overridden by --copilot-anyway)" if copilot_anyway else ""
        print(f"Copilot OTLP export detected: {'; '.join(copilot_signals)}{note}")
    print()
    for label, path, watermark_summary in rows:
        exists = "yes" if path.exists() else "no"
        print(f"{label:<40} exists={exists:<4} watermark={watermark_summary:<28} path={path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tokenomics local-file usage reader")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--sync", action="store_true", help="Read every source and upload")
    group.add_argument(
        "--status", action="store_true", help="Print what each source has, no upload"
    )
    group.add_argument(
        "--dry-run", action="store_true", help="Read every source and print counts, no upload"
    )
    parser.add_argument(
        "--jetbrains", action="store_true", help="Also scan JetBrains IDE Copilot stores"
    )
    parser.add_argument(
        "--copilot-anyway",
        action="store_true",
        help=(
            "Scan Copilot sources even though OTLP export looks configured on this "
            "machine (diagnostic use only -- WILL double-count if both paths reach Tokenomics)"
        ),
    )
    args = parser.parse_args(argv)

    if args.status or not (args.sync or args.dry_run):
        print_status(copilot_anyway=args.copilot_anyway)
        return 0

    summary = run_sync(
        dry_run=args.dry_run, jetbrains=args.jetbrains, copilot_anyway=args.copilot_anyway
    )
    for source, count in summary.items():
        print(f"{source}: {count}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException:
        # A scheduled reader that throws a traceback is a cron mailbox
        # filling up, not a session breaking -- but the whole point of
        # `--status` is that silent, quietly-broken success is worse than
        # either. Still: never a non-zero exit, same rule as the hook.
        sys.exit(0)
