"""Qwen Code: OTLP logs via `~/.qwen/settings.json`, plus the git-context hook.

**Not verified against the real, published binary** -- see
`otlp/dialects/qwen_code.py`'s module docstring for exactly what is confirmed
from Qwen Code's own docs versus assumed from its Gemini CLI ancestry. Every
other descriptor in this package was built by running the real CLI in Docker
against a fake endpoint first; this one is a documented starting point for
that same treatment (mirroring `test_gemini_cli_container.py`), not a
substitute for it.

What Qwen Code's own telemetry docs confirm, independent of the Gemini CLI
comparison:

- `QWEN_TELEMETRY_OTLP_ENDPOINT` / `QWEN_TELEMETRY_OTLP_PROTOCOL` (and the
  per-signal `_TRACES_ENDPOINT`/`_LOGS_ENDPOINT`/`_METRICS_ENDPOINT`
  variants) take precedence over the standard `OTEL_EXPORTER_OTLP_*` names,
  which are also accepted as a fallback.
- Event names are prefixed `qwen-code.` (a hyphen).
- Its own hook events for a worktree-changing call are `PreToolUse`/
  `PostToolUse` -- Claude's own spelling, unlike Gemini CLI's `BeforeTool`/
  `AfterTool` -- but session boundaries are documented as dotted lowercase
  (`session.start`/`session.end`).

What is *not* confirmed and inherited from Gemini CLI on the assumption nothing
changed: the `otlpEndpoint` bare-vs-suffixed behaviour, whether
`security.auth.selectedType`-style non-interactive auth exists at all (Qwen
Code's default provider is Alibaba's own DashScope, not Google's, so this key
may not exist under this name or any name), and whether `OTEL_EXPORTER_OTLP_HEADERS`
is honoured the same way for authenticating to our own receiver.
"""

from __future__ import annotations

import json

from onboarding.agent_configs import qwen_code_hooks
from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "qwen_code"
LABEL = "Qwen Code"

SETTINGS_PATH = "~/.qwen/settings.json"
HOOK_PATH = "/opt/tokenomics/hooks/cc_context.py"


def build(context: SetupContext) -> AgentDescriptor:
    settings = _settings(context)

    snippets = [
        Snippet(id="settings-json", label="Recommended", language="json", content=_dump(settings)),
        Snippet(
            id="shell",
            label="Shell (auth header)",
            language="bash",
            content=f"export OTEL_EXPORTER_OTLP_HEADERS={_shell_quote(_headers(context))}\n",
        ),
    ]

    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update Qwen Code",
            docs_url="https://github.com/QwenLM/qwen-code",
            command="npm install -g @qwen-code/qwen-code",
        ),
        steps=[
            Step(id="install", title="Install Qwen Code"),
            Step(
                id="settings",
                title=f"Write {SETTINGS_PATH}",
                detail=(
                    "Telemetry and hooks both live in this one file, following Gemini CLI's "
                    "own layout."
                ),
                snippet_id="settings-json",
            ),
            Step(
                id="headers",
                title="Export the ingest key as an OTLP header",
                snippet_id="shell",
            ),
            Step(id="first-session", title="Run one session"),
        ],
        snippets=snippets,
        verify=Verify(
            # The second half self-diagnoses the hook this smoke command
            # cannot: a "hello from Tokenomics" reply only proves Qwen Code itself
            # runs, not that its hooks block ever reaches this file.
            command=f'qwen -p "hello from Tokenomics" && python3 {HOOK_PATH} --doctor',
            endpoint=context.verify_url,
        ),
        notes=[
            "This descriptor is not yet verified against the real, published binary -- see "
            "otlp/dialects/qwen_code.py for exactly what is confirmed from Qwen Code's own docs "
            "versus assumed from its Gemini CLI ancestry. Run a container e2e test against the "
            "real @qwen-code/qwen-code CLI before trusting this for a real customer's bill.",
            "Event names are prefixed qwen-code. (a hyphen) -- otlp/dialects/qwen_code.py handles "
            "the rename onto our internal qwen_code tool key.",
            "Qwen Code defaults to Alibaba's own Qwen models via DashScope, not a Google "
            "account -- the non-interactive auth story here is unconfirmed and may need "
            "different settings keys entirely from Gemini CLI's security.auth.selectedType.",
            "Prompt and response content stay off wherever Qwen Code offers the same "
            "logPrompts-style switch Gemini CLI does; the receiver strips known content-shaped "
            "attributes at the boundary regardless.",
        ],
    )


def qwen_code_settings_json(context: SetupContext) -> dict:
    """Exposed so tests render the same JSON the descriptor ships -- see
    `docs/adding-an-agent.md` on using a descriptor's own rendering functions.
    """
    return _settings(context)


def _settings(context: SetupContext) -> dict:
    hooks = qwen_code_hooks(HOOK_PATH)
    return {
        "telemetry": {
            "enabled": True,
            "target": "local",
            "otlpEndpoint": context.endpoint,
            "otlpProtocol": "http",
            "logPrompts": False,
        },
        **hooks,
    }


def _headers(context: SetupContext) -> str:
    return f"Authorization=Bearer {context.ingest_key}"


def _dump(value: dict) -> str:
    return json.dumps(value, indent=2) + "\n"


def _shell_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"
