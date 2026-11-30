"""OpenAI Codex CLI: `[otel]` in ~/.codex/config.toml, plus the git-context hook.

Codex reads no OTEL_* environment variables for endpoint, headers or protocol --
only the config file -- so there is no shell snippet for it.

The hook config is a separate file (~/.codex/hooks.json) from the OTLP config
above -- `agent_configs.hook_config` generates it field-for-field identical to
Claude Code's own shape, since Codex's own hook engine is literally called
`ClaudeHooksEngine` (see agent_configs.py's module docstring). Without this
wired, a Codex tenant gets OTLP cost with no git-context attribution: every
row lands under __unallocated__ instead of a repository and branch.
"""

from __future__ import annotations

import json

from onboarding.agent_configs import CONFIG_PATHS, hook_config
from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "codex"
LABEL = "Codex CLI"

CONFIG_PATH = "~/.codex/config.toml"
HOOKS_CONFIG_PATH = CONFIG_PATHS["codex"]

# The literal path the hooks.json snippet below points its `args` at --
# matches gemini_cli.py's/qwen_code.py's own hook layout, and confirmed
# against the real, pinned Codex CLI in
# backend/tests/agent_e2e/test_codex_container.py, which mounts /opt/tokenomics
# read-only at this path.
HOOK_PATH = "/opt/tokenomics/hooks/cc_context.py"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update Codex CLI",
            docs_url="https://learn.chatgpt.com/docs/config-file/config-reference",
            command="npm install -g @openai/codex",
        ),
        steps=[
            Step(
                id="install",
                title="Install Codex CLI",
            ),
            Step(
                id="config",
                title=f"Add the [otel] block to {CONFIG_PATH}",
                detail=(
                    "Codex takes endpoint, headers and protocol from the config file only. "
                    "Setting OTEL_EXPORTER_OTLP_ENDPOINT has no effect."
                ),
                snippet_id="config-toml",
            ),
            Step(
                id="hooks",
                title=f"Add the hook config to {HOOKS_CONFIG_PATH}",
                detail=(
                    "Codex's hook engine speaks Claude Code's protocol field for field, so this "
                    "is the same hook that resolves repository and branch and joins them to the "
                    "session id above. Without it, Codex rows land under __unallocated__."
                ),
                snippet_id="hooks-json",
            ),
            Step(
                id="first-session",
                title="Run one Codex session",
                detail="Exporters batch asynchronously and flush on shutdown.",
            ),
        ],
        snippets=[
            Snippet(
                id="config-toml",
                label="Recommended",
                language="toml",
                content=_config_toml(context),
            ),
            Snippet(
                id="hooks-json",
                label="Recommended",
                language="json",
                content=json.dumps(hook_config("codex", HOOK_PATH), indent=2) + "\n",
            ),
        ],
        verify=Verify(
            # The second half self-diagnoses the hook this smoke command
            # cannot: a reply only proves Codex itself runs, not that the
            # hooks.json above ever reaches this file.
            command=f'codex exec "say hello" && python3 {HOOK_PATH} --doctor',
            endpoint=context.verify_url,
        ),
        notes=[
            "Codex OTLP endpoints are signal-specific: each exporter needs the full path, not a "
            "base URL. Setting `exporter` alone gives you logs and nothing else.",
            "`metrics_exporter` defaults to `statsig`, which is an OpenAI-hosted endpoint. Leaving "
            "it unset means your metrics go to OpenAI and not to us.",
            "Codex emits token counts -- input, output, cached, cache-write and reasoning -- but "
            "no cost. We derive cost from our own dated pricing table, which is what we do for "
            "every agent anyway.",
            "A `codex.turn_cost` event exists, but only from `codex app-server` with API-key auth "
            "against an OpenAI provider. A developer on a ChatGPT plan will never emit it, so do "
            "not plan around it.",
            "`log_user_prompt` stays false. Prompt content is not something we want to hold.",
            "`codex.tool_result` carries the full shell command and its stdout in its own "
            "`arguments`/`output` attributes, independently of log_user_prompt -- confirmed "
            "against the real, published CLI. `otlp/dialects/codex.py` allowlists Codex's "
            "attributes explicitly rather than relying on the generic denylist every other "
            "native-shape vendor uses, precisely because those two keys exist.",
            "Codex's OTLP `LogRecord.event_name` field is not an event name on this CLI -- it is "
            "a Rust source location from the tracing-crate bridge. The real name lives in an "
            "`event.name` attribute instead, which is why Codex needs a dialect at all despite "
            "otherwise speaking flat, native-shaped attributes.",
            "Codex's event shapes have been declared subject to change in the past. If a field "
            "stops arriving, that is the likely cause, and the verify check below will show it.",
            "On the pinned CLI release, `codex exec`'s own sandbox (even with "
            "--dangerously-bypass-hook-trust) gives hooks no writable view of the host "
            "filesystem, so this hook's spool-and-upload does not run yet -- see the BLOCKED "
            "note in backend/tests/agent_e2e/test_codex_container.py. Wire it anyway: the "
            "doctor check still confirms hooks.json itself is correctly in place, and "
            "attribution starts working with no further onboarding change the moment a future "
            "release grants hooks filesystem access.",
        ],
    )


def _config_toml(context: SetupContext) -> str:
    header = f'"Authorization" = "Bearer {context.ingest_key}"'
    environment = context.tenant_slug

    def exporter(signal: str) -> str:
        return (
            "{ otlp-http = { "
            f'endpoint = "{context.endpoint}/v1/{signal}", '
            'protocol = "binary", '
            f"headers = {{ {header} }} }} }}"
        )

    return f"""[otel]
environment = "{environment}"
log_user_prompt = false

# Logs carry the token counts on codex.sse_event.
exporter = {exporter("logs")}

# Spans are opt-in separately; `exporter` alone does not enable them.
trace_exporter = {exporter("traces")}

# Without this, metrics go to OpenAI's default statsig endpoint.
metrics_exporter = {exporter("metrics")}
"""
