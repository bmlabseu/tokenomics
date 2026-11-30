"""Aider: opt-in analytics exist, but they are not OTLP and not attribution-shaped.

Marked unsupported rather than hidden -- see `onboarding/agents/cursor.py`'s
module docstring for why a missing tab is a worse claim than "not yet, and
here is why."

Verified against Aider's own analytics docs (aider.chat/docs/more/analytics.html):
Aider's `--analytics` flag opt-in sends anonymous, UUID4-keyed usage events to
PostHog -- either Aider's own project or a customer's own PostHog instance via
`--analytics-posthog-project-api-key`/`--analytics-posthog-host`. That is a
different wire protocol from OTLP (PostHog's capture API, not
`/v1/logs`), so nothing here goes through a dialect the way a vendor's OTLP
export would.

Even a from-scratch PostHog-capture receiver would not give us what this
product needs. Aider's analytics track *feature usage* (which commands, which
models, roughly how many tokens) against an anonymous identifier with no
git context at all -- no session id joinable to a repository or branch, no
per-PR attribution possible even in principle. Token counts exist; cost and
per-session identity do not.
"""

from __future__ import annotations

from onboarding.agents.base import AgentDescriptor, SetupContext, Verify

KEY = "aider"
LABEL = "Aider"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=False,
        reason=(
            "Aider's opt-in analytics (--analytics) speak PostHog's capture protocol, not OTLP, "
            "and are keyed by an anonymous UUID4 with no git context at all -- there is no session "
            "id to join to a repository, branch or pull request even in principle, which is the "
            "whole basis of this product's attribution."
        ),
        verify=Verify(endpoint=context.verify_url),
        notes=[
            "Analytics are opt-in (--analytics) and can be pointed at a self-hosted PostHog "
            "(--analytics-posthog-project-api-key, --analytics-posthog-host), but that is a "
            "different wire protocol from the OTLP this product terminates -- there is no "
            "dialect for a non-OTLP transport, only an agent-side adapter, and nothing in "
            "Aider's analytics carries git context to attribute against.",
            "Aider explicitly never collects code, chat messages, keys or personal info in its "
            "analytics -- a real privacy property, just not one that produces a billable, "
            "attributable session the way this product needs.",
            "No hook or plugin mechanism exists for lifecycle events (session start, tool use, "
            "before/after edit).",
        ],
    )
