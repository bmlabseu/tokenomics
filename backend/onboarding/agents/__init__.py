"""Registry of CLI-agent setup descriptors.

Adding an agent is a new module plus one line here. Nothing in the setup view
knows any agent by name.
"""

from __future__ import annotations

from onboarding.agents import (
    aider,
    amp,
    claude_code,
    cline,
    codex,
    copilot,
    cursor,
    dsh,
    gemini_cli,
    goose,
    kilo_code,
    kimi_cli,
    qwen_code,
    reasonix,
)
from onboarding.agents.base import AgentDescriptor, SetupContext

# Order is the order of the tabs. Complete and correct first.
BUILDERS = (
    claude_code.build,
    codex.build,
    copilot.build,
    cursor.build,
    gemini_cli.build,
    qwen_code.build,
    dsh.build,
    reasonix.build,
    goose.build,
    kimi_cli.build,
    aider.build,
    cline.build,
    kilo_code.build,
    amp.build,
)


def describe_all(context: SetupContext) -> list[AgentDescriptor]:
    return [build(context) for build in BUILDERS]


def describe(key: str, context: SetupContext) -> AgentDescriptor | None:
    for descriptor in describe_all(context):
        if descriptor.key == key:
            return descriptor
    return None


__all__ = ["BUILDERS", "AgentDescriptor", "SetupContext", "describe", "describe_all"]
