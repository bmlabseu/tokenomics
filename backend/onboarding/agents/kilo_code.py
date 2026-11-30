"""Kilo Code: a Cline fork, VS Code extension only, telemetry posture unconfirmed.

Marked unsupported rather than hidden -- see `onboarding/agents/cursor.py`'s
module docstring for why.

Kilo Code forked Cline and, per its own public positioning, deliberately
diverges on transparency and user control ("no black-box middleware sitting
between your editor and your chosen model"). Whether that extends to keeping,
modifying or stripping Cline's own OpenTelemetry support (see
`onboarding/agents/cline.py`) could not be confirmed from available
documentation. Like Cline, it has no standalone CLI -- only a VS Code
extension -- so even a confirmed telemetry surface would need the same
cloud-dashboard-vs-local-file resolution Cline's own descriptor flags before
this product could template a config for it.
"""

from __future__ import annotations

from onboarding.agents.base import AgentDescriptor, SetupContext, Verify

KEY = "kilo_code"
LABEL = "Kilo Code"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=False,
        reason=(
            "Kilo Code is a VS Code extension with no standalone CLI, forked from Cline. Whether "
            "it kept, changed or removed Cline's own OpenTelemetry support could not be confirmed "
            "from available documentation."
        ),
        verify=Verify(endpoint=context.verify_url),
        notes=[
            "Unlike every other descriptor in this package, this one was not verified against "
            "either a real binary or even a documentation page describing Kilo Code's own "
            "telemetry -- see onboarding/agents/cline.py for what is confirmed on the parent "
            "project, which this note inherits rather than restates.",
            "Re-evaluate once Kilo Code publishes its own telemetry documentation, or file an "
            "upstream issue asking directly -- guessing at a fork's divergence from its parent is "
            "exactly the kind of assumption this repository's other agent integrations were built "
            "to avoid (see docs/adding-an-agent.md).",
        ],
    )
