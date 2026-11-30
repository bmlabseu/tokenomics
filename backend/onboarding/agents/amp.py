"""Amp (Sourcegraph): telemetry, threads and settings all pass through to ampcode.com.

Marked unsupported rather than hidden -- see `onboarding/agents/cursor.py`'s
module docstring for why.

Amp does have a real CLI with a headless mode, unlike Cline/Kilo Code. But
its own documentation states that "everything related to authentication,
threads, telemetry, and settings passes through to ampcode.com" -- Amp's own
hosted service is the only destination for its telemetry, the same
SaaS-only-push shape as Cursor's OpenTelemetry Export. No environment
variable, config file, or CLI flag advertising a self-hosted or
customer-configurable OTLP endpoint was found in Amp's public documentation
(manual, appendix, or SDK docs).
"""

from __future__ import annotations

from onboarding.agents.base import AgentDescriptor, SetupContext, Verify

KEY = "amp"
LABEL = "Amp"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=False,
        reason=(
            "Amp's own documentation states that authentication, threads, telemetry and settings "
            "all pass through to ampcode.com -- there is no customer-configurable OTLP endpoint or "
            "config file to point at our own receiver."
        ),
        verify=Verify(endpoint=context.verify_url),
        notes=[
            "Amp has a real CLI with a headless mode (unlike Cline/Kilo Code), which would "
            "otherwise make it a strong candidate for the same treatment as Codex or Gemini CLI -- "
            "the blocker here is purely that its telemetry destination is not configurable, not "
            "that it lacks a scriptable surface.",
            "Re-evaluate if Sourcegraph documents a self-hosted or OTLP-compatible telemetry "
            "export path for Amp; none was found as of this writing.",
        ],
    )
