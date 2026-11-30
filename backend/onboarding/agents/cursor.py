"""Cursor: no client-side OpenTelemetry exporter, but a local-file reader.

Cursor's own OTLP export is a server-side push from Cursor's cloud that needs
an internet-facing collector and an Enterprise-plan beta -- there is still
nothing a developer can point at us directly. `agent/readers/local_usage.py`
instead reads Cursor's local `state.vscdb` SQLite store on a cron/launchd
schedule, which is why this descriptor can now say `supported=True`: the
honesty this file owes the reader is disclosing what that path *cannot* do,
not just showing a working snippet.

`READER_PATH` mirrors the hook-wired descriptors' own `HOOK_PATH` constants
(e.g. `claude_code.HOOK_PATH`, `gemini_cli.HOOK_PATH`): there is no download
endpoint behind either -- `agent/hooks/cc_context.py` is likewise never
served by Django (see that module's own docstring and the plugin-marketplace/
MDM note in `claude_code.py`) -- so the reader, like the hook, is assumed
already on disk at a concrete, documented path rather than a placeholder a
developer has to invent themselves.
"""

from __future__ import annotations

from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "cursor"
LABEL = "Cursor"

# Matches the hook constants' own layout convention (e.g.
# gemini_cli.HOOK_PATH's "/opt/tokenomics/hooks/cc_context.py") -- concrete, not
# the "/path/to/local_usage.py" placeholder this used to carry.
READER_PATH = "/opt/tokenomics/readers/local_usage.py"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="The local-file reader (agent/readers/local_usage.py)",
            docs_url="/docs/local-readers",
        ),
        steps=[
            Step(
                id="download",
                title="Copy the reader onto the machine running Cursor",
                detail=(
                    "A single stdlib-only Python file. It never touches Cursor's live "
                    "database -- it copies state.vscdb (and its -wal file) to a tempdir "
                    "and reads that copy."
                ),
            ),
            Step(
                id="schedule",
                title="Run it on a schedule",
                detail="Every 15 minutes is enough; Cursor writes new bubbles continuously.",
                snippet_id="cron",
            ),
            Step(
                id="verify",
                title="Check it once",
                detail="--status prints what it found without uploading anything.",
                snippet_id="status",
            ),
        ],
        snippets=[
            Snippet(
                id="cron",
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
            Snippet(
                id="status",
                label="Shell",
                language="bash",
                content=(
                    f"TOKENOMICS_ENDPOINT={context.endpoint} TOKENOMICS_TOKEN={context.ingest_key} "
                    f"python3 {READER_PATH} --status\n"
                ),
            ),
        ],
        verify=Verify(command=f"python3 {READER_PATH} --status", endpoint=context.verify_url),
        notes=[
            "No repository attribution: Cursor's workspace mapping is a local folder "
            "path, not a git remote, so Cursor rows land under __unallocated__ rather "
            "than a repo/PR. Run the Cursor Admin API connector alongside this if "
            "per-repo Cursor spend matters to you.",
            "Cursor stopped writing per-bubble token counts in its v3 storage format. "
            "Where that happens, the reader estimates tokens from the reply's character "
            "count (roughly 4 characters per token) and marks the row estimated -- it "
            "never uploads the reply text itself, only the resulting count.",
            "Rows recovered from the older agentKv fallback carry no per-message "
            "timestamp; the reader stamps them with the database file's last-modified "
            "time instead and marks the row as such.",
            "180-day lookback: Cursor's own bubble store is not a full history, so a "
            "first run only backfills the last six months.",
        ],
        alternative={
            "kind": "connector",
            "label": "Cursor Admin API",
            "detail": (
                "Poll /teams/filtered-usage-events for per-event, per-user, per-model token "
                "counts and charged cents, including per-repo attribution the local reader "
                "cannot provide. Needs a paid team plan and an admin API key."
            ),
            "docs_url": "https://cursor.com/docs/account/teams/admin-api",
        },
    )
