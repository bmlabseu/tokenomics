"""GitHub Copilot: first-party OTLP from VS Code and the Copilot CLI.

Headers are only expressible through enterprise-managed settings, so the
managed JSON is the recommended path rather than an also-ran.

`READER_PATH` (for the local-file-reader fallback below) mirrors the
hook-wired descriptors' own `HOOK_PATH` constants -- see cursor.py's module
docstring for why: neither the reader nor the hook is served by Django, so
both are referenced by a concrete, documented on-disk path rather than a
placeholder.
"""

from __future__ import annotations

import json

from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "copilot"
LABEL = "GitHub Copilot"

READER_PATH = "/opt/tokenomics/readers/local_usage.py"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="GitHub Copilot in VS Code, or the Copilot CLI",
            docs_url="https://code.visualstudio.com/docs/agents/guides/monitoring-agents",
        ),
        steps=[
            Step(
                id="managed",
                title="Add the telemetry block to enterprise-managed settings",
                detail=(
                    "This is the only route that can set an Authorization header, and it locks "
                    "content capture off for the whole fleet."
                ),
                snippet_id="managed-settings",
            ),
            Step(
                id="single-machine",
                title="Or configure one machine",
                detail=(
                    "Use this to try it out. Whether Copilot honours "
                    "OTEL_EXPORTER_OTLP_HEADERS is not documented, so confirm with the verify "
                    "step before rolling it out."
                ),
                snippet_id="shell",
            ),
            Step(
                id="first-session",
                title="Run one Copilot chat or agent turn",
            ),
            Step(
                id="local-reader",
                title="Or run the local-file reader",
                detail=(
                    "No managed settings to roll out: agent/readers/local_usage.py reads the "
                    "CLI's session-store.db, VS Code's OTel agent-traces.db, the legacy "
                    "events.jsonl legs, VS Code chat session journals, workspace transcripts and "
                    "(opt-in) JetBrains IDE stores directly, and posts the same shape this page's "
                    "managed route does. Turning on the two VS Code OTel-exporter settings above "
                    "(`github.copilot.chat.otel.enabled` and `...otlpEndpoint`) also populates "
                    "agent-traces.db, which the reader prefers -- full input/output/cache token "
                    "counts, not just output. If this machine's OTLP export is already configured "
                    "-- the managed-settings block above, the shell snippet, or these two VS Code "
                    "settings -- the reader detects that on its own and stands every Copilot "
                    "source down rather than double-counting the same request under two ids; "
                    "`--copilot-anyway` overrides it for diagnostics only."
                ),
                snippet_id="local-reader-cron",
            ),
        ],
        snippets=[
            Snippet(
                id="managed-settings",
                label="Recommended",
                language="json",
                content=json.dumps(_managed_settings(context), indent=2) + "\n",
            ),
            Snippet(
                id="shell",
                label="Shell",
                language="bash",
                content=(
                    "export COPILOT_OTEL_ENABLED=true\n"
                    f"export OTEL_EXPORTER_OTLP_ENDPOINT='{context.endpoint}'\n"
                    "export OTEL_EXPORTER_OTLP_PROTOCOL='http/protobuf'\n"
                    "export OTEL_EXPORTER_OTLP_HEADERS="
                    f"'Authorization=Bearer {context.ingest_key}'\n"
                ),
            ),
            Snippet(
                id="vscode-settings",
                label="VS Code settings.json",
                language="json",
                content=json.dumps(
                    {
                        "github.copilot.chat.otel.enabled": True,
                        "github.copilot.chat.otel.otlpEndpoint": context.endpoint,
                    },
                    indent=2,
                )
                + "\n",
            ),
            Snippet(
                id="local-reader-cron",
                label="cron",
                language="bash",
                content=(
                    f"TOKENOMICS_ENDPOINT={context.endpoint}\n"
                    f"TOKENOMICS_TOKEN={context.ingest_key}\n"
                    "*/15 * * * * "
                    "TOKENOMICS_ENDPOINT=$TOKENOMICS_ENDPOINT TOKENOMICS_TOKEN=$TOKENOMICS_TOKEN "
                    f"python3 {READER_PATH} --sync\n"
                ),
            ),
        ],
        verify=Verify(command="", endpoint=context.verify_url),
        notes=[
            "Enterprise-managed OpenTelemetry export covers VS Code and the Copilot CLI. GitHub "
            "documents it as not supported for JetBrains, the Copilot app, or the cloud agent.",
            "`captureContent` is false and `lockCaptureContent` is true, so prompts and responses "
            "cannot be turned on by an individual developer.",
            "Copilot emits token counts on `gen_ai.client.token.usage` but no cost. We derive cost "
            "from our own pricing table. Actual invoiced dollars come from GitHub's billing usage "
            "API, which is a separate connector.",
            "The VS Code settings route cannot set an Authorization header. Use it only against a "
            "collector inside your network that does not need one.",
            "The legacy Copilot usage and metrics REST APIs were sunset in 2026. The current "
            "report endpoints are 1-day or 28-day rollups with no cost field, which is why "
            "client-side OTLP is the better source for anything per-session.",
            "The local reader is the only path that covers JetBrains IDEs (IntelliJ, PyCharm, "
            "...) -- GitHub does not support enterprise-managed OTel export there. JetBrains "
            "rows carry no token counts at all; the reader estimates output tokens from the "
            "reply's character count and marks the row estimated, never uploading the reply "
            "text itself.",
        ],
    )


def _managed_settings(context: SetupContext) -> dict:
    resource_attributes: dict[str, str] = {"deployment.environment": context.tenant_slug}
    if context.team_external_id:
        resource_attributes["team.id"] = context.team_external_id

    return {
        "telemetry": {
            "enabled": True,
            "endpoint": context.endpoint,
            "protocol": "http/protobuf",
            "captureContent": False,
            "lockCaptureContent": True,
            "serviceName": "github-copilot",
            "resourceAttributes": resource_attributes,
            "headers": {"Authorization": f"Bearer {context.ingest_key}"},
        }
    }
