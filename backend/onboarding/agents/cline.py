"""Cline: a VS Code extension with cloud-dashboard-configured telemetry, not a CLI.

Marked unsupported rather than hidden -- see `onboarding/agents/cursor.py`'s
module docstring for why.

Cline does have real OpenTelemetry support (metrics and structured logs;
traces are documented as "not yet implemented"), which puts it ahead of
Cursor's server-side-only push. But two things keep it out of the same tier
as a CLI agent: it has no standalone CLI at all, only a VS Code extension, so
there is nothing to install and configure the way `npm install -g <cli>` and
a settings file work for every other agent here; and its own docs describe
OTel configuration as "Remote Configuration from the dashboard" -- Cline's
own cloud console, not a local file this product can template the way
`managed-settings.json`/`settings.json` work for Claude Code or Gemini CLI.
A live GitHub issue also reports `CLINE_OTEL_RESOURCE_ATTRIBUTES` not
reaching a custom endpoint at all (cline/cline#8586), so even the
environment-variable path is not confirmed reliable.
"""

from __future__ import annotations

from onboarding.agents.base import AgentDescriptor, SetupContext, Verify

KEY = "cline"
LABEL = "Cline"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=False,
        reason=(
            "Cline is a VS Code extension with no standalone CLI, and its own OpenTelemetry "
            "configuration is described as remote configuration from Cline's own dashboard rather "
            "than a local file this product can generate and deploy to a fleet."
        ),
        verify=Verify(endpoint=context.verify_url),
        notes=[
            "Cline does export metrics and structured logs over OpenTelemetry (traces are "
            "documented as not yet implemented) -- real telemetry, unlike Cursor's "
            "server-side-only push, but gated behind Cline's own cloud dashboard rather "
            "than a per-machine config file.",
            "A live upstream issue (cline/cline#8586) reports CLINE_OTEL_RESOURCE_ATTRIBUTES not "
            "reaching a custom OTLP endpoint at all, so even the environment-variable path is not "
            "confirmed reliable as of this writing.",
            "Re-evaluate if Cline ships a documented, per-machine OTLP configuration file -- the "
            "underlying signal already looks like it would fit this product's shape.",
        ],
    )
