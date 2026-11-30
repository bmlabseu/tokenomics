#!/usr/bin/env python3
"""Tokenomics's Kimi CLI usage sidecar.

Kimi CLI (github.com/MoonshotAI/kimi-cli) has no OpenTelemetry export at all --
its own "telemetry" is a proprietary product-analytics pipeline that posts to
Moonshot's own `https://telemetry-logs.kimi.com/v1/event`
(`src/kimi_cli/telemetry/transport.py`), unrelated to cost and never read
here. Its hook payloads (`src/kimi_cli/hooks/events.py`) carry no token counts
either, the same gap Reasonix has.

What Kimi CLI *does* have that Reasonix does not: every session persists a
`wire.jsonl` transcript to disk (`~/.kimi/sessions/<md5(cwd)>/<session_id>/
wire.jsonl`, `src/kimi_cli/metadata.py::WorkDirMeta.sessions_dir` +
`src/kimi_cli/session.py`) that includes a `StatusUpdate` wire message after
every LLM step, carrying `token_usage` in kosong's own `TokenUsage` shape
(`input_other`/`output`/`input_cache_read`/`input_cache_creation` --
`packages/kosong/src/kosong/chat_provider/__init__.py`). This is a genuine,
in-process usage record, just not one Kimi CLI exports anywhere -- so this
sidecar reads the same file the CLI itself already writes, rather than
intercepting anything, and turns new `StatusUpdate` lines into OTLP.

Invoked as a `Stop` (after every turn) and `SessionEnd` (final catch-up) hook
via `hooks/tokenomics-hook`, alongside -- not instead of -- the shared
`cc_context.py` hook that gives line/git attribution the same way it does for
every other agent. Reads only `session_id`/`cwd` off the hook payload on
stdin; never reads a prompt, a tool argument, or any wire.jsonl field other
than `type` and `token_usage`.

Model/provider come from `~/.kimi/config.toml`'s `default_model` -- resolved
once per invocation, not per event. A session that switches models mid-run
with Kimi CLI's own `/model` command, or is launched with a CLI override this
sidecar cannot see, has every event in that run attributed to the
session-start model instead; a documented limitation, not a silent one (see
`onboarding/agents/kimi_cli.py`).

Standard library only, Python 3.11+ (tomllib), matching tokenomics-reasonix-sidecar.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

SIDECAR_NAME = "tokenomics"
SIDECAR_VERSION = "0.1.0"

UPLOAD_TIMEOUT_S = 5.0
SPOOL_MAX_BYTES = 1 * 1024 * 1024

# A vendor-spelled provider `type` (kimi-cli's own config.toml vocabulary) onto
# our own price-book names. Never merged into otlp/enrich.py's PROVIDER_ALIASES:
# that registry is for strings observed on an OTLP wire, and this sidecar's own
# output is already normalised before it ever reaches the wire.
_PROVIDER_TYPE_MAP = {
    "kimi": "moonshot",
    "openai_legacy": "openai",
    "openai_responses": "openai",
    "anthropic": "anthropic",
    "gemini": "google",
    "google_genai": "google",
    "vertexai": "google",
}

# kosong's own TokenUsage field names (packages/kosong/src/kosong/chat_provider/
# __init__.py) onto the canonical names otlp/enrich.py's TOKEN_ATTRIBUTES reads.
# `input_other` is documented there as "excluding input_cache_read and
# input_cache_creation" -- the same accounting Claude Code's own `input_tokens`
# uses, so this is a rename, not a recomputation.
_TOKEN_RENAME = {
    "input_other": "input_tokens",
    "output": "output_tokens",
    "input_cache_read": "cache_read_tokens",
    "input_cache_creation": "cache_creation_tokens",
}


def _state_dir() -> Path:
    return Path(os.environ.get("TOKENOMICS_STATE_DIR") or (Path.home() / ".claude" / "tokenomics"))


def _share_dir() -> Path:
    return Path(os.environ.get("KIMI_SHARE_DIR") or (Path.home() / ".kimi"))


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write_json(path: Path, value) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
    except OSError:
        pass


def _wire_file_path(cwd: str, session_id: str) -> Path:
    """`~/.kimi/sessions/<md5(cwd)>/<session_id>/wire.jsonl`.

    Must stay byte-identical to `WorkDirMeta.sessions_dir` in
    `src/kimi_cli/metadata.py`: `md5(self.path.encode("utf-8")).hexdigest()`
    of the work directory's path string, verbatim -- no normalisation, no
    trailing-slash handling, because kimi-cli itself does none either.
    """
    digest = hashlib.md5(cwd.encode("utf-8")).hexdigest()  # noqa: S324 -- matching kimi-cli's own hash, not a security use
    return _share_dir() / "sessions" / digest / session_id / "wire.jsonl"


def _resolve_model_and_provider() -> tuple[str, str]:
    """Reads `default_model` out of `~/.kimi/config.toml` once per invocation.

    Never raises: a config the sidecar cannot parse or a model it cannot
    resolve lands the row unpriced (model/provider empty) rather than
    blocking the usage figures that *did* resolve.
    """
    config_path = _share_dir() / "config.toml"
    try:
        with config_path.open("rb") as handle:
            config = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return "", ""

    default_model = config.get("default_model") or ""
    models = config.get("models") or {}
    providers = config.get("providers") or {}
    if not isinstance(models, dict) or not isinstance(providers, dict):
        return "", ""

    model_entry = models.get(default_model) or {}
    if not isinstance(model_entry, dict):
        return "", ""
    model = str(model_entry.get("model") or "")

    provider_key = model_entry.get("provider") or ""
    provider_entry = providers.get(provider_key) or {}
    provider_type = ""
    if isinstance(provider_entry, dict):
        provider_type = str(provider_entry.get("type") or "")
    provider = _PROVIDER_TYPE_MAP.get(provider_type, provider_type)

    return model, provider


def _offsets_path() -> Path:
    return _state_dir() / "kimi-cli-offsets.json"


def _new_lines(wire_path: Path, session_id: str) -> list[str]:
    """Lines appended to `wire.jsonl` since this sidecar last read it.

    The offset is advanced to the file's current size unconditionally after a
    successful read, even if nothing usable was found on this pass -- an
    event this sidecar does not understand yet must not be re-read forever.
    """
    try:
        size = wire_path.stat().st_size
    except OSError:
        return []

    offsets = _read_json(_offsets_path(), {})
    if not isinstance(offsets, dict):
        offsets = {}
    start = int(offsets.get(session_id) or 0)
    if start >= size:
        return []

    try:
        with wire_path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read(size - start)
    except OSError:
        return []

    offsets[session_id] = size
    _write_json(_offsets_path(), offsets)
    return chunk.decode("utf-8", errors="replace").splitlines()


def _usage_events(lines: list[str]) -> list[dict]:
    """`StatusUpdate` wire messages carrying `token_usage`, oldest first.

    Reads only `message.type` and `message.payload.token_usage`/`message_id`
    off each line -- never `user_message`, `trace_input`, `trace_output`, or
    any other field a wire record can carry alongside these.
    """
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        message = record.get("message") if isinstance(record, dict) else None
        if not isinstance(message, dict) or message.get("type") != "StatusUpdate":
            continue
        payload = message.get("payload") or {}
        usage = payload.get("token_usage") if isinstance(payload, dict) else None
        if not isinstance(usage, dict) or not usage:
            continue
        events.append(
            {
                "ts": record.get("timestamp") or time.time(),
                "usage": usage,
                "message_id": payload.get("message_id") or "",
            }
        )
    return events


def _build_export(session_id: str, model: str, provider: str, events: list[dict]) -> dict:
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "kimi-cli-tokenomics"}},
                        {"key": "service.version", "value": {"stringValue": SIDECAR_VERSION}},
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {
                            "name": "tokenomics.kimi-cli-sidecar",
                            "version": SIDECAR_VERSION,
                        },
                        "logRecords": [
                            _log_record(session_id, model, provider, event) for event in events
                        ],
                    }
                ],
            }
        ]
    }


def _log_record(session_id: str, model: str, provider: str, event: dict) -> dict:
    attributes = {
        "session.id": session_id,
        "model": model,
        "provider": provider,
        "request_id": event["message_id"],
    }
    for source_key, canonical_key in _TOKEN_RENAME.items():
        value = event["usage"].get(source_key)
        if value:
            attributes[canonical_key] = str(value)

    ts_ns = int(float(event["ts"]) * 1e9)
    return {
        "timeUnixNano": str(ts_ns),
        "observedTimeUnixNano": str(time.time_ns()),
        "severityNumber": 9,
        "severityText": "INFO",
        "body": {"stringValue": "kimi_cli.api_request"},
        "attributes": [
            {"key": key, "value": {"stringValue": value}} for key, value in attributes.items()
        ],
    }


def _post(endpoint: str, token: str, data: str) -> tuple[bool, bool]:
    """POST one export payload. Returns (delivered, retryable-if-not)."""
    url = endpoint.rstrip("/") + "/v1/logs"
    request = urllib.request.Request(
        url,
        data=data.encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"{SIDECAR_NAME}-kimi-cli-sidecar/{SIDECAR_VERSION}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        return False, exc.code == 429 or exc.code >= 500
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, True
    if 200 <= status < 300:
        return True, False
    return False, status == 429 or status >= 500


def _spool_path() -> Path:
    return _state_dir() / "kimi-cli-spool.jsonl"


def _spool(line: str) -> None:
    try:
        path = _spool_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > SPOOL_MAX_BYTES:
            lines = path.read_text().splitlines()
            path.write_text("\n".join(lines[len(lines) // 2 :]) + "\n")
        with path.open("a") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _send_or_spool(endpoint: str, token: str, data: str) -> None:
    if not endpoint or not token:
        _spool(data)
        return
    ok, retryable = _post(endpoint, token, data)
    if not ok and retryable:
        _spool(data)


def _retry_spool(endpoint: str, token: str) -> None:
    path = _spool_path()
    if not endpoint or not token or not path.exists():
        return
    try:
        lines = [line for line in path.read_text().splitlines() if line.strip()]
    except OSError:
        return
    if not lines:
        return

    remaining = []
    for line in lines:
        ok, _retryable = _post(endpoint, token, line)
        if not ok:
            remaining.append(line)

    try:
        if remaining:
            path.write_text("\n".join(remaining) + "\n")
        else:
            path.unlink()
    except OSError:
        pass


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}

    session_id = payload.get("session_id") or ""
    cwd = payload.get("cwd") or os.getcwd()
    endpoint = os.environ.get("TOKENOMICS_ENDPOINT", "")
    token = os.environ.get("TOKENOMICS_TOKEN", "")

    if session_id:
        wire_path = _wire_file_path(cwd, session_id)
        lines = _new_lines(wire_path, session_id)
        events = _usage_events(lines)
        if events:
            model, provider = _resolve_model_and_provider()
            export = _build_export(session_id, model, provider, events)
            _send_or_spool(endpoint, token, json.dumps(export, separators=(",", ":")))

    _retry_spool(endpoint, token)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        # Never fail the developer's session over a usage-reporting bug.
        raise SystemExit(0) from None
