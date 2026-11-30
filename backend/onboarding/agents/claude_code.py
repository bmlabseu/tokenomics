"""Claude Code: OTLP metrics and logs, plus the git-context hook.

The snippet is generated from `agent/managed-settings.json` rather than a copy
of it, so the file stays the single source of truth for what we ship.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from django.conf import settings

from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "claude_code"
LABEL = "Claude Code"

ENDPOINT_PLACEHOLDER = "https://app.example.com"
KEY_PLACEHOLDER = "REPLACE_WITH_TENANT_INGEST_KEY"

# The literal path `agent/managed-settings.json`'s own hooks block points at
# (the MDM fallback layout). Kept here rather than parsed back out of the
# template so the verify step below does not depend on the template having
# rendered successfully first.
HOOK_PATH = "/opt/tokenomics/cc_context.py"

# Matches READER_PATH's own layout convention in onboarding/agents/cursor.py
# -- there is no download endpoint behind this either; the probe is assumed
# already on disk at a concrete, documented path.
QUOTA_PROBE_PATH = "/opt/tokenomics/readers/quota_probe.py"

# The repo checkout first, then the layout the container image uses.
_TEMPLATE_CANDIDATES = (
    Path(__file__).resolve().parents[3] / "agent" / "managed-settings.json",
    Path("/opt/agent/managed-settings.json"),
)

# Resource attribute values become label values on every datapoint; the template
# documents that they may not contain spaces, commas or equals signs.
_UNSAFE_ATTR = re.compile(r"[\s,=]+")


def build(context: SetupContext) -> AgentDescriptor:
    template = _template()
    managed = _managed_settings(template, context)
    env = managed.get("env", {})

    snippets = [
        Snippet(
            id="managed-settings",
            label="Recommended",
            language="json",
            content=json.dumps(managed, indent=2) + "\n",
        ),
        Snippet(
            id="shell",
            label="Shell",
            language="bash",
            content="".join(
                f"export {name}={_shell_quote(value)}\n" for name, value in env.items()
            ),
        ),
        Snippet(
            id="announcement",
            label="Announcement to your team",
            language="markdown",
            content=_announcement(context),
        ),
        Snippet(
            id="quota-cron",
            label="cron",
            language="bash",
            content=(
                f"TOKENOMICS_ENDPOINT={context.endpoint}\n"
                f"TOKENOMICS_TOKEN={context.ingest_key}\n"
                "*/30 * * * * "
                "TOKENOMICS_ENDPOINT=$TOKENOMICS_ENDPOINT TOKENOMICS_TOKEN=$TOKENOMICS_TOKEN "
                f"python3 {QUOTA_PROBE_PATH} --sync\n"
            ),
        ),
    ]

    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update Claude Code",
            docs_url="https://docs.claude.com/en/docs/claude-code/setup",
            command="npm install -g @anthropic-ai/claude-code",
        ),
        steps=[
            Step(
                id="install",
                title="Install Claude Code",
                detail="Any recent version. Telemetry is off until the settings below are applied.",
            ),
            Step(
                id="announce",
                title="Announce the rollout before applying settings",
                detail=(
                    "Setting OTEL_EXPORTER_OTLP_ENDPOINT triggers a one-time approval dialog on "
                    "each machine, and Claude Code exits if it is rejected."
                ),
                snippet_id="announcement",
            ),
            Step(
                id="apply",
                title="Apply the managed settings",
                detail=(
                    "Teams and Enterprise organisations can paste this into the claude.ai admin "
                    "console. Otherwise drop it in the managed-settings directory for the platform."
                ),
                snippet_id="managed-settings",
            ),
            Step(
                id="restart",
                title="Restart Claude Code and approve the exporter",
                detail="Approve the one-time prompt about the telemetry endpoint.",
            ),
            Step(
                id="first-session",
                title="Run one session",
                detail="Metrics export every 30s and logs every 20s, so allow a minute.",
            ),
            Step(
                id="quota-probe",
                title="(Optional) Enable live quota polling",
                detail=(
                    "A separate, stdlib-only script that reads Claude Code's own OAuth "
                    "credential and reports the account's 5-hour/weekly usage against its "
                    "cap. Undocumented vendor endpoint, best-effort: it degrades to "
                    "reporting `unreachable` rather than failing loudly if Anthropic changes "
                    "the response shape, and does not block anything above if skipped."
                ),
                snippet_id="quota-cron",
            ),
        ],
        snippets=snippets,
        verify=Verify(
            # The second half self-diagnoses the hook this smoke command
            # cannot: a reply only proves Claude Code itself runs, not that
            # the managed settings' hooks block ever reaches this file.
            command=f'claude -p "hello from Tokenomics" && python3 {HOOK_PATH} --doctor',
            endpoint=context.verify_url,
        ),
        notes=[
            "Teams and Enterprise organisations can paste this JSON straight into the claude.ai "
            "admin console with no MDM at all. The console policy carries both the `env` block "
            "and `hooks`, so a whole org can be onboarded without touching a single laptop.",
            "OTEL_EXPORTER_OTLP_ENDPOINT always triggers a one-time security approval dialog, and "
            "Claude Code exits if the developer rejects it. Announce the rollout first — an "
            "unannounced dialog reads as malware and costs you the fleet.",
            "Without MDM or the admin console, deploy to "
            "/Library/Application Support/ClaudeCode/managed-settings.d/ on macOS, "
            "/etc/claude-code/managed-settings.d/ on Linux, or via GPO on Windows.",
            "Prompt and tool content stay off. OTEL_LOG_USER_PROMPTS and friends are deliberately "
            "absent, and the receiver strips those attributes again if a developer turns them on.",
            "Claude Code drops telemetry silently when an export fails, so treat the verify step "
            "as part of the rollout rather than an optional check.",
            "The quota probe (agent/readers/quota_probe.py) calls an undocumented Anthropic "
            "usage endpoint with the same OAuth credential Claude Code itself already has on "
            "disk -- there is no public API for '5-hour cap remaining'. It reads that "
            "credential, never writes or refreshes it, and uploads only used/limit/reset "
            "numbers, never the token. Anthropic can change or remove this endpoint without "
            "notice; `--status` reports `unreachable`/`unauthorized`/`shape-changed` rather "
            "than failing silently when it does, and nothing else in this rollout depends on "
            "it working.",
        ],
    )


@lru_cache(maxsize=1)
def _template() -> dict:
    override = getattr(settings, "TOKENOMICS_MANAGED_SETTINGS_PATH", "")
    for candidate in ([Path(override)] if override else []) + list(_TEMPLATE_CANDIDATES):
        if candidate.is_file():
            return json.loads(candidate.read_text())
    raise FileNotFoundError("agent/managed-settings.json not found; cannot render the snippet")


def _managed_settings(template: dict, context: SetupContext) -> dict:
    managed = _strip_comments(template)
    env = managed.get("env", {})

    for name, value in list(env.items()):
        env[name] = value.replace(ENDPOINT_PLACEHOLDER, context.endpoint).replace(
            KEY_PLACEHOLDER, context.ingest_key
        )

    env["TOKENOMICS_COLLECT_LOCAL_REPOS"] = "1" if context.collect_local_repos else "0"
    env["TOKENOMICS_COLLECT_UNKNOWN_REPOS"] = "1" if context.collect_unknown_repos else "0"
    if context.repo_allow:
        env["TOKENOMICS_REPO_ALLOW"] = ",".join(context.repo_allow)
    else:
        # Better absent than shipped with a placeholder in it. With no rule the
        # hook collects every remote and lets the server decide, which is the
        # right behaviour before anyone has said which remotes are theirs --
        # and the day a pull request webhook arrives, the live policy rides the
        # ingest response and this file stops being the answer anyway.
        env.pop("TOKENOMICS_REPO_ALLOW", None)

    attributes = _resource_attributes(context)
    if attributes:
        env["OTEL_RESOURCE_ATTRIBUTES"] = attributes
    else:
        # Better absent than shipped with REPLACE_WITH_TEAM in it: team is
        # resolved server-side from the membership anyway.
        env.pop("OTEL_RESOURCE_ATTRIBUTES", None)

    return managed


def _resource_attributes(context: SetupContext) -> str:
    parts = []
    if context.team_external_id:
        parts.append(f"team.id={_attr(context.team_external_id)}")
    if context.cost_center:
        parts.append(f"cost_center={_attr(context.cost_center)}")
    return ",".join(parts)


def _attr(value: str) -> str:
    return _UNSAFE_ATTR.sub("_", value.strip())


def _strip_comments(node):
    """Drop the template's `$comment*` documentation keys."""
    if isinstance(node, dict):
        return {
            key: _strip_comments(value)
            for key, value in node.items()
            if not key.startswith("$comment")
        }
    if isinstance(node, list):
        return [_strip_comments(item) for item in node]
    return node


def _shell_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def _announcement(context: SetupContext) -> str:
    return f"""**Heads-up: Claude Code telemetry for {context.tenant_name}**

From <date>, Claude Code on your machine reports usage to our own instance at
`{context.endpoint}`.

**The first time you start Claude Code after this change, it will ask you to approve
a telemetry endpoint. Approve it.** If you reject the prompt, Claude Code exits and
will not start until it is approved.

What is collected: model, token counts, duration, session id, and the repository and
branch you were on.

What is **not** collected: your prompts, Claude's responses, your source code, tool
output, or shell commands. Those settings are off, and the server strips them again
if anything sends them.

Why: so we can attribute AI spend to repositories and pull requests instead of
guessing from one org-wide invoice.

Questions go to <owner>.
"""
