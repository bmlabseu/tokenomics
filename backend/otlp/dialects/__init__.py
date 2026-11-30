"""Registry of OTLP dialects: vendors whose export shape is not our own.

`decode.py` imports this package; this package must never import `decode`
back. It does import `enrich` for the one registry of known event prefixes
that both the no-dialect acceptance check and dialect selection need to agree
on -- keeping it in `enrich` (which neither `decode` nor the dialects need to
feed data back into) is what keeps that import one-directional.
"""

from __future__ import annotations

from otlp import enrich
from otlp.dialects.base import Canonical, Dialect, kvlist_to_dict
from otlp.dialects.claude_code import ClaudeCodeDialect
from otlp.dialects.codex import CodexDialect
from otlp.dialects.copilot import CopilotDialect
from otlp.dialects.cursor import CursorDialect
from otlp.dialects.dsh import DshDialect
from otlp.dialects.gemini_cli import GeminiCliDialect
from otlp.dialects.goose import GooseDialect
from otlp.dialects.kimi_cli import KimiCliDialect
from otlp.dialects.qwen_code import QwenCodeDialect
from otlp.dialects.reasonix import ReasonixDialect

__all__ = ["KNOWN_EVENT_PREFIXES", "Canonical", "Dialect", "kvlist_to_dict", "select"]

DIALECTS: tuple[Dialect, ...] = (
    ClaudeCodeDialect(),
    CodexDialect(),
    GeminiCliDialect(),
    QwenCodeDialect(),
    DshDialect(),
    ReasonixDialect(),
    KimiCliDialect(),
    CursorDialect(),
    CopilotDialect(),
    # Trace-span dialect: only decode_traces ever calls this one.
    # decode_logs's scope_logs loop will never see a Goose LogRecord match
    # here since Goose's own log events (goose.session_starts and friends)
    # carry session-wide totals this dialect deliberately has nothing to
    # say about -- see enrich.py's TOOL_BY_EVENT_PREFIX comment.
    GooseDialect(),
)

# One registry for "is this event namespace something we understand", shared
# by the no-dialect acceptance path in decode.py and anything else that needs
# to ask the same question. Importing rather than duplicating the prefix list
# is what keeps a newly onboarded tool from being accepted in one place and
# silently rejected in the other.
KNOWN_EVENT_PREFIXES = frozenset(enrich.TOOL_BY_EVENT_PREFIX)


def select(scope_name: str, resource: dict[str, str]) -> Dialect | None:
    for dialect in DIALECTS:
        if dialect.matches(scope_name, resource):
            return dialect
    return None
