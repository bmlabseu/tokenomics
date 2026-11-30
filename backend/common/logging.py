"""Structured logging with a PII backstop.

The decoder strips prompts before storage; this stops an exception traceback
carrying a request body from putting them in the logs anyway.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from common import request_id as request_ctx

# Ordered most-specific first; each pattern keeps its label so a reader can see
# that something was removed rather than wondering why a message looks odd.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{8,}"), "<anthropic-key>"),
    (re.compile(r"\bal_(?:read_|ingest_)?[A-Za-z0-9_\-]{16,}"), "<tokenomics-key>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "<github-token>"),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"), "<gitlab-token>"),
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
        "<private-key>",
    ),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer <redacted>"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "<email>"),
]

MAX_MESSAGE_CHARS = 8000


def scrub(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class PiiScrubFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True

        cleaned = scrub(message)
        if len(cleaned) > MAX_MESSAGE_CHARS:
            cleaned = f"{cleaned[:MAX_MESSAGE_CHARS]}… <truncated>"

        if cleaned != message or record.args:
            record.msg = cleaned
            record.args = ()

        if record.exc_text:
            record.exc_text = scrub(record.exc_text)
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with tenant context when available."""

    RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
        "asctime",
        "message",
        "taskName",
    }

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }

        # Anything passed via `extra=` lands here. `tenant_id` in particular is
        # what makes a production incident tractable.
        for key, value in record.__dict__.items():
            if key not in self.RESERVED and not key.startswith("_"):
                payload[key] = value

        # An explicit `extra=` value always wins -- a caller who already knew
        # the tenant (a request outside the OTLP receiver, for instance) said
        # so on purpose, and the ambient contextvar must not override it.
        if "request_id" not in payload:
            rid = request_ctx.request_id.get()
            if rid:
                payload["request_id"] = rid
        if "tenant_id" not in payload:
            tid = request_ctx.tenant_id.get()
            if tid:
                payload["tenant_id"] = tid

        if record.exc_info:
            payload["exc"] = scrub(self.formatException(record.exc_info))

        return json.dumps(payload, default=str, separators=(",", ":"))


def scrub_event(event: dict, hint: dict) -> dict:
    """Sentry `before_send` hook: run the same PII backstop over an event.

    The decoder strips prompts before storage, but an unhandled exception's
    message -- or a log record forwarded to Sentry by its logging integration
    -- can still carry one, and Sentry's own scrubbing does not know our
    patterns (Anthropic/Tokenomics/GitHub/GitLab keys, bearer tokens, emails).
    """
    message = event.get("message")
    if message:
        event["message"] = scrub(message)

    logentry = event.get("logentry")
    if logentry and logentry.get("message"):
        logentry["message"] = scrub(logentry["message"])

    for exc in (event.get("exception") or {}).get("values") or []:
        if exc.get("value"):
            exc["value"] = scrub(exc["value"])

    return event
