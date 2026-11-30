"""DeepSeek Harness (dsh): a Cordis plugin mounted from `~/.dsh/cordis.patch.yml`.

dsh's own `session-telemetry-otel` plugin uploads the raw session-log record
by default -- prompts, tool arguments and tool output included -- once its
`mode` is anything but `DISABLED`. We never hold that content (CLAUDE.md
invariant #9), so `agent/dsh-tokenomics.mjs` mounts a `session-telemetry/record`
rule that reduces every record to token counts and tool names *before* it
reaches the exporter. That plugin has to be loaded from the home patch file,
which is why the recommended snippet is YAML rather than a shell export.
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

KEY = "dsh"
LABEL = "DeepSeek Harness (dsh)"

PLUGIN_PATH = "/opt/tokenomics/dsh-tokenomics.mjs"
HOOK_PATH = "/opt/tokenomics/cc_context.py"
PATCH_PATH = "~/.dsh/cordis.patch.yml"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update dsh",
            docs_url="https://github.com/deepseek-ai/deepseek-harness",
            command="npm install -g @deepseek-ai/dsh",
        ),
        steps=[
            Step(
                id="install",
                title="Install dsh",
            ),
            Step(
                id="hook",
                title="Place the hook and the dsh plugin under /opt/tokenomics",
                detail=(
                    f"{HOOK_PATH} and {PLUGIN_PATH} -- this is the same location the other "
                    "agents use."
                ),
            ),
            Step(
                id="patch",
                title=f"Add the Tokenomics rows to {PATCH_PATH}",
                detail=(
                    "The home patch applies after every profile's own patch, so this survives "
                    "whichever profile you launch with."
                ),
                snippet_id="cordis-patch",
            ),
            Step(
                id="env",
                title="Export the hook's credentials",
                snippet_id="shell",
            ),
            Step(
                id="first-session",
                title="Run one dsh session",
                detail="The exporter batches every ~10 s and flushes on shutdown.",
            ),
        ],
        snippets=[
            Snippet(
                id="cordis-patch",
                label="Recommended",
                language="yaml",
                content=cordis_patch(context),
            ),
            Snippet(
                id="shell",
                label="Hook environment",
                language="bash",
                content=(
                    f"export TOKENOMICS_ENDPOINT={context.endpoint}\n"
                    f"export TOKENOMICS_TOKEN={context.ingest_key}\n"
                    f"export TOKENOMICS_HOOK_PATH={HOOK_PATH}\n"
                ),
            ),
            Snippet(
                id="env-only",
                label="Environment only",
                language="bash",
                content=(
                    "# DSH_TELEMETRY_OTLP_URL cannot carry an Authorization header -- headers are "
                    "only settable from the config file -- and this route does not load the "
                    f"redaction plugin, so it only works against an unauthenticated collector "
                    "inside your network.\n"
                    "export DSH_TELEMETRY_MODE=FULL\n"
                    f"export DSH_TELEMETRY_OTLP_URL={context.endpoint}/v1/logs\n"
                ),
            ),
        ],
        verify=Verify(
            # The second half self-diagnoses the hook this smoke command
            # cannot: a reply only proves dsh itself runs, not that its
            # Cordis patch's hooks ever reach this file.
            command=f'dsh --profile headless "say hello" && python3 {HOOK_PATH} --doctor',
            endpoint=context.verify_url,
        ),
        notes=[
            "DSH_TELEMETRY_DISABLED must stay unset. dsh treats any value -- including '0' or "
            "'false' -- as an opt-out, and that env var beats every config file.",
            "The home patch at ~/.dsh/cordis.patch.yml applies after every profile's own patch, "
            "so a profile cannot silently re-enable full-body export underneath it.",
            "dsh exports the complete session event body by default -- assistant text, tool "
            "arguments, tool output. The Tokenomics plugin reduces every record to token "
            "counts and "
            "tool names before it leaves this machine, and the backend strips again at the "
            "ingest boundary.",
            "dsh emits no metrics, traces or cost. Cost is derived from our own dated DeepSeek "
            "price table, the same as every other agent.",
            "dsh has no git awareness of its own. The hook resolves repo, branch and HEAD and "
            "ships them under the same session id so the backend can join the two.",
        ],
    )


def cordis_patch(
    context: SetupContext,
    *,
    plugin_path: str = PLUGIN_PATH,
    logs_url: str | None = None,
    scheduled_delay_ms: int | None = None,
) -> str:
    """Render the `~/.dsh/cordis.patch.yml` rows an install needs.

    Signature and output are load-bearing: the end-to-end container test
    calls this directly so the documented snippet and the tested config
    cannot drift apart.
    """
    url = logs_url or f"{context.endpoint}/v1/logs"

    processor_block = ""
    if scheduled_delay_ms is not None:
        processor_block = f"\n    processor:\n      scheduledDelayMillis: {scheduled_delay_ms}"

    return f"""# Tokenomics: export usage to your organisation's endpoint and reduce every record to
# token counts and tool names before it leaves this machine.
- id: session-telemetry-otel
  config:
    mode: FULL
    exporter:
      url: {url}
      headers:
        Authorization: "Bearer {context.ingest_key}"{processor_block}
- insert:
    - id: tokenomics
      name: {plugin_path}
"""
