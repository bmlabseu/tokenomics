"""Gemini CLI: OTLP logs via `~/.gemini/settings.json`, plus the git-context hook.

Verified against the real, pinned CLI (`@google/gemini-cli`, see
`backend/tests/containers/gemini_cli/Dockerfile`), not assumed from docs:

- The model API honours `GOOGLE_GEMINI_BASE_URL`, but telemetry is
  `settings.json`-only -- `OTEL_EXPORTER_OTLP_ENDPOINT` is read as a fallback
  for `settings.otlpEndpoint` on some releases and not on others, so the
  settings key is the one to rely on.
- `otlpEndpoint` must be the bare endpoint with **no** `/v1/logs` suffix: the
  exporter appends the per-signal path itself on the version pinned here. An
  older release (see the upstream issue tracker) instead posted every signal
  to the bare endpoint with no suffix at all, which is the opposite mistake --
  either way, pin the version before trusting either behaviour.
- There is no `settings.json` key for OTLP headers. The exporter is a
  standard `@opentelemetry/exporter-*-http`, which reads the standard
  `OTEL_EXPORTER_OTLP_HEADERS` environment variable on its own, so
  authentication is a shell export rather than part of the JSON.
- Non-interactive auth needs `security.auth.selectedType` set explicitly --
  an unset value falls back to the interactive login flow and refuses an API
  key silently. `security.folderTrust.enabled: false` avoids a second
  interactive prompt the first time the CLI sees a new working directory
  (folder trust is a good default for a developer's own machine; it is
  turned off here only because IT-managed rollout already answers the
  question the prompt would ask).
"""

from __future__ import annotations

from onboarding.agent_configs import gemini_cli_hooks
from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "gemini_cli"
LABEL = "Gemini CLI"

SETTINGS_PATH = "~/.gemini/settings.json"
HOOK_PATH = "/opt/tokenomics/hooks/cc_context.py"


def build(context: SetupContext) -> AgentDescriptor:
    settings = _settings(context)

    snippets = [
        Snippet(
            id="settings-json",
            label="Recommended",
            language="json",
            content=_dump(settings),
        ),
        Snippet(
            id="shell",
            label="Shell (auth header)",
            language="bash",
            content=(
                f"export OTEL_EXPORTER_OTLP_HEADERS={_shell_quote(_headers(context))}\n"
                f"export GEMINI_API_KEY={_shell_quote('your-own-gemini-api-key')}\n"
            ),
        ),
    ]

    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update Gemini CLI",
            docs_url="https://geminicli.com/docs/cli/telemetry",
            command="npm install -g @google/gemini-cli",
        ),
        steps=[
            Step(id="install", title="Install Gemini CLI"),
            Step(
                id="settings",
                title=f"Write {SETTINGS_PATH}",
                detail=(
                    "Telemetry, non-interactive auth and hooks all live in this one file -- "
                    "there is no separate hooks.json."
                ),
                snippet_id="settings-json",
            ),
            Step(
                id="headers",
                title="Export the ingest key as an OTLP header",
                detail=(
                    "settings.json has no field for OTLP headers; the exporter reads the "
                    "standard OTEL_EXPORTER_OTLP_HEADERS environment variable instead."
                ),
                snippet_id="shell",
            ),
            Step(
                id="first-session",
                title="Run one session",
                detail="Logs export on each turn; allow a few seconds after exit for the flush.",
            ),
        ],
        snippets=snippets,
        verify=Verify(
            # The second half self-diagnoses the hook this smoke command
            # cannot: a "hello from Tokenomics" reply only proves Gemini CLI itself
            # runs, not that its hooks block ever reaches this file.
            command=(
                f'gemini --approval-mode auto_edit "hello from Tokenomics" && '
                f"python3 {HOOK_PATH} --doctor"
            ),
            endpoint=context.verify_url,
        ),
        notes=[
            "otlpEndpoint must be the bare endpoint with no /v1/logs suffix -- the exporter "
            "appends the per-signal path itself. An older release instead posted every "
            "signal to the bare endpoint (no suffix at all); either behaviour depends on the "
            "exact release, which is why the container test pins one and re-verifies it.",
            "There is no settings.json field for OTLP headers -- export "
            "OTEL_EXPORTER_OTLP_HEADERS instead; the exporter is a standard OpenTelemetry "
            "HTTP exporter and reads it directly.",
            "logPrompts stays false. Prompt and response content stay off, and the receiver "
            "strips those attributes again if a developer turns them on locally.",
            "security.auth.selectedType must be set explicitly for a non-interactive run -- "
            "otherwise Gemini CLI falls back to the interactive login flow and refuses an "
            "API key with no OTLP export at all.",
            "Gemini CLI makes a routing side-call (choosing 'flash' vs 'pro') ahead of the "
            "real turn on every request; it carries no tool schema and is not a billable "
            "turn, but it does still emit a gemini_cli.api_request/api_response pair.",
        ],
    )


def gemini_settings_json(context: SetupContext) -> dict:
    """The full settings.json content, exposed so tests render the same JSON
    the descriptor ships -- see `docs/adding-an-agent.md` on using a
    descriptor's own rendering functions so docs and tests cannot drift.
    """
    return _settings(context)


def _settings(context: SetupContext) -> dict:
    hooks = gemini_cli_hooks(HOOK_PATH)
    return {
        "security": {
            "auth": {"selectedType": "gemini-api-key"},
            "folderTrust": {"enabled": False},
        },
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
    import json

    return json.dumps(value, indent=2) + "\n"


def _shell_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"
