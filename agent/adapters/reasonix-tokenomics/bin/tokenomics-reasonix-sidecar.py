#!/usr/bin/env python3
"""Tokenomics's Reasonix extension-protocol sidecar.

Reasonix has no OpenTelemetry support, and its shell-hook payloads
(tokenomics-hook, alongside it in this plugin) carry no token usage at all -- just
event name, tool name and cwd. The only place usage exists is the extension
protocol's `provider.response` event, which is delivered to a separate helper
process the host speaks JSON-RPC to over stdio. A runtime helper is therefore
the only seam available for cost, not a design choice made for its own sake;
line attribution stays on the shell-hook path this file does not touch.

This process is an observer only. It answers every `extension/intercept`
with `continue` immediately and never returns a `replace` or `block` -- it
does not change what Reasonix does, and it never reads or forwards prompt,
response or reasoning text (CLAUDE.md invariant #9). `provider.response`
carries `text`/`reasoning` fields; this file reads `usage` off that payload
and nothing else. `tool.before`/`tool.after` carry `arguments`/`result`
fields (`internal/extension/dispatch/payloads.go`); this file reads only
`name` and `isError`, to pair a call with its result and time it -- the
argument and result strings are never touched. `provider.request` is read
only to timestamp the request side of the request/response FIFO pairing
below; the assembled request body itself is never read.

Deliberately not a caller of `agent/hooks/cc_context.py`: that file is a
script with argv parsing and module-level state built for a synchronous
hook invocation, not an importable library, and this process's lifecycle
(long-lived, JSON-RPC over stdio, threaded flush) is a different shape
entirely. Standard library only, Python 3.11+ (tomllib).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

SIDECAR_NAME = "tokenomics"
SIDECAR_VERSION = "0.1.0"
PROTOCOL_VERSION = "2"

# Must stay a subset of reasonix-plugin.json's runtime.intercepts -- the host
# rejects the handshake otherwise (capability_not_declared).
#
# tool.before/tool.after: pure observation to derive call_id + duration_ms
# for the per-session tool-call panel; see _tool_before/_tool_after.
# provider.request: paired FIFO with provider.response to get exact LLM wall
# time for reasonix.api_request's duration_ms -- Reasonix's own usage payload
# carries no timing at all.
INTERCEPTS = [
    "agent.before_start",
    "provider.request",
    "provider.response",
    "session.start",
    "session.end",
    "tool.before",
    "tool.after",
]

SPOOL_MAX_BYTES = 1 * 1024 * 1024
FLUSH_INTERVAL_S = 2.0
UPLOAD_TIMEOUT_S = 5.0


def _result_response(id_: object, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _error_response(id_: object, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _load_toml(path: Path) -> dict:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


class Sidecar:
    def __init__(self) -> None:
        self.state_dir = Path(
            os.environ.get("TOKENOMICS_STATE_DIR") or (Path.home() / ".claude" / "tokenomics")
        )
        self.spool_path = self.state_dir / "reasonix-spool.jsonl"

        self.session_id = ""
        self.workspace_root = ""
        self.current_model = ""
        self.current_provider = ""
        self._request_counter = 0

        # tool.before/tool.after pairing. Neither payload carries a call id
        # (payloads.go's ToolBeforePayload/ToolAfterPayload have only
        # name/arguments/result/isError), so pairing is FIFO by tool name:
        # exact for the common case (a batch's writer tools always execute
        # serially -- internal/agent/execute_batch.go), and only capable of
        # mispairing two calls to the *same* tool name that raced inside one
        # batch's read-only fan-out. There is no id on the wire to do better.
        self._tool_open: dict[str, list[dict]] = {}
        self._tool_call_seq = 0

        # provider.request/provider.response pairing, FIFO per session, for
        # api_request's duration_ms (exact LLM wall time). Reasonix issues one
        # in-flight provider call at a time per agent, so FIFO is exact here.
        self._provider_request_pending: list[dict] = []

        # (event_name, time_unix_nano, attributes) -- kept as a tuple so
        # tool_call/tool_result can each carry their own measured timestamp
        # instead of the flush-time "now" every row used before them.
        self._pending: list[tuple[str, int, dict]] = []
        self._pending_lock = threading.Lock()
        self._stdout_lock = threading.Lock()
        self._flush_now = threading.Event()
        self._stop = threading.Event()
        self._shutdown_timeout_s = 5.0
        self._flush_thread: threading.Thread | None = None

    # -- wire helpers ---------------------------------------------------

    def _log(self, message: str) -> None:
        print(f"tokenomics-reasonix-sidecar: {message}", file=sys.stderr, flush=True)

    def _send(self, message: dict) -> None:
        line = json.dumps(message, separators=(",", ":"))
        with self._stdout_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    # -- JSON-RPC dispatch ------------------------------------------------

    def run(self) -> None:
        self._flush_thread = threading.Thread(target=self._flush_loop, daemon=True)
        self._flush_thread.start()
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                self._handle_line(line)
            except Exception as exc:
                self._log(f"error handling message: {exc}")
        # stdin closed: the host has finished the shutdown sequence (or died).
        self._stop.set()
        self._flush_now.set()
        if self._flush_thread is not None:
            self._flush_thread.join(timeout=self._shutdown_timeout_s)

    def _handle_line(self, line: str) -> None:
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            self._log(f"unparsable line ({exc}); keeping connection open")
            self._send(_error_response(None, -32600, "invalid JSON"))
            return
        if not isinstance(message, dict):
            self._send(_error_response(None, -32600, "request must be a JSON object"))
            return
        self._dispatch(message)

    def _dispatch(self, message: dict) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            # A response frame to something we never sent (we send none). Ignore.
            return
        msg_id = message.get("id")
        params = message.get("params") or {}

        if method == "extension/initialize":
            self._handle_initialize(msg_id, params)
        elif method == "extension/initialized":
            pass
        elif method == "extension/intercept":
            self._handle_intercept(msg_id, params)
        elif method == "extension/event":
            self._handle_event(params)
        elif method == "extension/shutdown":
            self._handle_shutdown(msg_id, params)
        elif msg_id is not None:
            self._send(_error_response(msg_id, -32601, f"method not found: {method}"))
        # An unknown notification (no id) is silently ignored: JSON-RPC gives
        # a notification sender nothing to receive a reply anyway.

    def _handle_initialize(self, msg_id: object, params: dict) -> None:
        session = params.get("session") or {}
        self.session_id = session.get("sessionId") or self.session_id
        self.workspace_root = session.get("workspaceRoot") or self.workspace_root
        self._send(
            _result_response(
                msg_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "name": SIDECAR_NAME,
                    "version": SIDECAR_VERSION,
                    "subscriptions": list(INTERCEPTS),
                    "stateSchemaVersion": 0,
                },
            )
        )

    def _handle_intercept(self, msg_id: object, params: dict) -> None:
        # This sidecar only observes -- every intercept passes through
        # unchanged, answered synchronously well inside the host's 5s budget.
        del params
        self._send(_result_response(msg_id, {"decision": "continue"}))

    def _handle_event(self, params: dict) -> None:
        event = params.get("event")
        payload = params.get("payload") or {}

        if event == "agent.before_start":
            provider_name = payload.get("model") or ""
            session_id = payload.get("sessionId")
            if session_id:
                self.session_id = session_id
            self.current_model, self.current_provider = self._resolve_model(provider_name)
        elif event == "session.start":
            # SessionPayload carries sessionPath/phase, not a session id --
            # agent.before_start's sessionId is the identity we key rows on.
            # Kept as an explicit no-op rather than an absent case so every
            # intercept this sidecar subscribes to (INTERCEPTS) is accounted
            # for at the call site.
            pass
        elif event == "provider.request":
            self._provider_request_pending.append(
                {"ts_ns": time.time_ns(), "mono_ns": time.monotonic_ns()}
            )
        elif event == "provider.response":
            usage = payload.get("usage")
            if usage:
                self._enqueue_usage_row(usage)
        elif event == "tool.before":
            self._tool_before(payload)
        elif event == "tool.after":
            self._tool_after(payload)
        elif event == "session.end":
            self._flush_now.set()

    def _handle_shutdown(self, msg_id: object, params: dict) -> None:
        timeout_millis = params.get("timeoutMillis") or 2000
        try:
            self._shutdown_timeout_s = max(float(timeout_millis) / 1000.0, 0.1)
        except (TypeError, ValueError):
            self._shutdown_timeout_s = 2.0
        self._send(_result_response(msg_id, {"accepted": True}))
        self._flush_now.set()

    # -- model resolution -------------------------------------------------

    def _resolve_model(self, provider_name: str) -> tuple[str, str]:
        if not provider_name:
            return "", ""

        home = Path(os.environ.get("REASONIX_HOME") or (Path.home() / ".reasonix"))
        merged = dict(_load_toml(home / "config.toml"))
        if self.workspace_root:
            # <workspaceRoot>/reasonix.toml overrides the home config key for
            # key; a workspace with no such file simply contributes nothing.
            merged.update(_load_toml(Path(self.workspace_root) / "reasonix.toml"))

        providers = merged.get("providers") or []
        entry = next(
            (p for p in providers if isinstance(p, dict) and p.get("name") == provider_name),
            None,
        )
        if entry is None:
            # Unresolvable: land as an unpriced row (provider name doubling
            # as the model), not a silent zero.
            return provider_name, provider_name

        model_id = entry.get("default") or entry.get("model")
        if not model_id:
            models = entry.get("models") or []
            model_id = models[0] if models else None
        if not model_id:
            return provider_name, provider_name

        name = str(entry.get("name") or provider_name)
        base_url = str(entry.get("base_url") or "")
        if "deepseek" in name.lower() or "deepseek" in base_url.lower():
            provider_label = "deepseek"
        else:
            provider_label = name
        return str(model_id), provider_label

    # -- rows and export ----------------------------------------------------

    def _enqueue_usage_row(self, usage: dict) -> None:
        prompt_tokens = int(usage.get("promptTokens") or 0)
        completion_tokens = int(usage.get("completionTokens") or 0)
        cache_hit_tokens = int(usage.get("cacheHitTokens") or 0)
        reasoning_tokens = int(usage.get("reasoningTokens") or 0)
        finish_reason = usage.get("finishReason") or ""

        self._request_counter += 1
        session = self.session_id or "unknown"
        now_ns = time.time_ns()

        # FIFO-paired against provider.request: Reasonix keeps one in-flight
        # provider call per agent, so the oldest open request is always this
        # response's own request. A response with no matching request (should
        # not happen; defensive only) leaves duration_ms out rather than
        # guessing at it.
        duration_ms = ""
        if self._provider_request_pending:
            opened = self._provider_request_pending.pop(0)
            duration_ms = str(max(int((time.monotonic_ns() - opened["mono_ns"]) / 1_000_000), 0))

        row = {
            "session.id": self.session_id or "",
            "model": self.current_model or "",
            "provider": self.current_provider or "",
            "input_tokens": str(max(prompt_tokens - cache_hit_tokens, 0)),
            "output_tokens": str(completion_tokens),
            "cache_read_tokens": str(cache_hit_tokens),
            "reasoning_tokens": str(reasoning_tokens),
            "reasoning_billed_in_output": "true",
            "finish_reason": str(finish_reason),
            "request_id": f"{session}:{self._request_counter}",
            # No "turn" attribute: nothing in the extension protocol's
            # agent.before_start / provider.response payloads carries one.
        }
        if duration_ms:
            row["duration_ms"] = duration_ms
        with self._pending_lock:
            self._pending.append(("reasonix.api_request", now_ns, row))

    def _tool_before(self, payload: dict) -> None:
        name = payload.get("name") or ""
        if not name:
            # ToolBeforePayload.Validate requires a non-empty name host-side;
            # an empty one here means something upstream is already broken --
            # nothing to key a FIFO slot on either way.
            return
        self._tool_call_seq += 1
        session = self.session_id or "unknown"
        entry = {
            "call_id": f"{session}:{self._tool_call_seq}",
            "ts_ns": time.time_ns(),
            "mono_ns": time.monotonic_ns(),
        }
        self._tool_open.setdefault(name, []).append(entry)

    def _tool_after(self, payload: dict) -> None:
        name = payload.get("name") or ""
        open_calls = self._tool_open.get(name)
        if not open_calls:
            # tool.after with no open tool.before for this name: nothing to
            # pair against. Never invent a call id for half a pair, and never
            # read payload["arguments"]/["result"] -- see the module docstring.
            return
        opened = open_calls.pop(0)
        after_ts_ns = time.time_ns()
        duration_ms = max(int((time.monotonic_ns() - opened["mono_ns"]) / 1_000_000), 0)
        success = "false" if payload.get("isError") else "true"
        call_id = opened["call_id"]
        # Reasonix's extension protocol carries no turn/step concept at all
        # (payloads.go has nothing resembling dsh's turn/step fields) -- left
        # empty rather than fabricated; agg_session_step's (0, 0) bucket is
        # exactly "this agent does not report turn/step" (see
        # clickhouse/migrations/0022_session_step_aggregates.sql).
        turn = ""

        with self._pending_lock:
            self._pending.append(
                (
                    "reasonix.tool_call",
                    opened["ts_ns"],
                    {
                        "session.id": self.session_id or "",
                        "tool_name": str(name),
                        "call_id": call_id,
                        "turn": turn,
                    },
                )
            )
            self._pending.append(
                (
                    "reasonix.tool_result",
                    after_ts_ns,
                    {
                        "session.id": self.session_id or "",
                        "tool_name": str(name),
                        "call_id": call_id,
                        "success": success,
                        "duration_ms": str(duration_ms),
                        "turn": turn,
                    },
                )
            )

    def _flush_loop(self) -> None:
        while not self._stop.is_set():
            self._flush_now.wait(timeout=FLUSH_INTERVAL_S)
            self._flush_now.clear()
            try:
                self._do_flush()
            except Exception as exc:
                self._log(f"flush failed: {exc}")
        try:
            self._do_flush()
        except Exception as exc:
            self._log(f"final flush failed: {exc}")

    def _do_flush(self) -> None:
        with self._pending_lock:
            rows, self._pending = self._pending, []

        if rows:
            body = _build_export(rows)
            data = json.dumps(body, separators=(",", ":"))
            self._send_or_spool(data)

        self._retry_spool()

    def _send_or_spool(self, data: str) -> None:
        endpoint = os.environ.get("TOKENOMICS_ENDPOINT")
        token = os.environ.get("TOKENOMICS_TOKEN")
        if not endpoint or not token:
            self._spool(data)
            return

        ok, retryable = _post(endpoint, token, data, self._log)
        if not ok and retryable:
            self._spool(data)

    def _retry_spool(self) -> None:
        if not self.spool_path.exists():
            return
        endpoint = os.environ.get("TOKENOMICS_ENDPOINT")
        token = os.environ.get("TOKENOMICS_TOKEN")
        if not endpoint or not token:
            return

        try:
            lines = [ln for ln in self.spool_path.read_text().splitlines() if ln.strip()]
        except OSError:
            return
        if not lines:
            return

        remaining = []
        for line in lines:
            ok, _retryable = _post(endpoint, token, line, self._log)
            if not ok:
                remaining.append(line)

        try:
            if remaining:
                self.spool_path.write_text("\n".join(remaining) + "\n")
            else:
                self.spool_path.unlink()
        except OSError as exc:
            self._log(f"spool rewrite failed: {exc}")

    def _spool(self, line: str) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            # An outage must not fill the developer's disk. Drop the oldest
            # half on overflow, same as agent/hooks/cc_context.py's spool().
            if self.spool_path.exists() and self.spool_path.stat().st_size > SPOOL_MAX_BYTES:
                lines = self.spool_path.read_text().splitlines()
                self.spool_path.write_text("\n".join(lines[len(lines) // 2 :]) + "\n")
            with self.spool_path.open("a") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            self._log(f"spool write failed: {exc}")


def _build_export(rows: list[tuple[str, int, dict]]) -> dict:
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "reasonix-tokenomics"}},
                        {"key": "service.version", "value": {"stringValue": SIDECAR_VERSION}},
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {
                            "name": "tokenomics.reasonix-sidecar",
                            "version": SIDECAR_VERSION,
                        },
                        "logRecords": [
                            _log_record(event_name, ts_ns, row) for event_name, ts_ns, row in rows
                        ],
                    }
                ],
            }
        ]
    }


def _log_record(event_name: str, ts_ns: int, row: dict) -> dict:
    # ts_ns is the measured moment the row describes (tool.before's ts for
    # reasonix.tool_call, tool.after's for reasonix.tool_result) -- not flush
    # time, which would collapse every row in a batch onto the same instant
    # and make call_ts/result_ts ordering in agg_session_tool_call meaningless.
    observed_ns = str(time.time_ns())
    return {
        "timeUnixNano": str(ts_ns),
        "observedTimeUnixNano": observed_ns,
        "severityNumber": 9,
        "severityText": "INFO",
        "body": {"stringValue": event_name},
        "attributes": [{"key": key, "value": {"stringValue": value}} for key, value in row.items()],
    }


def _post(endpoint: str, token: str, data: str, log) -> tuple[bool, bool]:
    """POST one export payload. Returns (delivered, retryable-if-not)."""
    url = endpoint.rstrip("/") + "/v1/logs"
    request = urllib.request.Request(
        url,
        data=data.encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "tokenomics-reasonix-sidecar/0.1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as response:
            status = response.status
            if 200 <= status < 300:
                return True, False
            if status == 429 or status >= 500:
                return False, True
            return False, False  # other 4xx: not our data's fault to keep retrying
    except urllib.error.HTTPError as exc:
        if exc.code == 429 or exc.code >= 500:
            return False, True
        return False, False
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log(f"export request failed: {exc}")
        return False, True


def main() -> None:
    try:
        Sidecar().run()
    except Exception as exc:
        print(f"tokenomics-reasonix-sidecar: fatal: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
