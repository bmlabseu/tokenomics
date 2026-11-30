"""Reasonix: shell hooks for line attribution, a runtime sidecar for usage.

Reasonix has no OpenTelemetry support. Its own hook payloads (PreToolUse,
PostToolUse, SessionStart, SessionEnd) carry event name, tool name and cwd --
never a token count -- because usage only exists on the extension protocol's
`provider.response` event, delivered to a separate helper process the host
speaks JSON-RPC to over stdio. So unlike Codex or Copilot, getting cost out of
Reasonix needs two different mechanisms at once: the same shell-hook approach
every other agent here uses for line attribution, plus a runtime helper for
usage that has no shell-hook equivalent at all. The recommended path installs
both together as one plugin (`agent/adapters/reasonix-tokenomics/`); the
"hooks only" fallback below gets line attribution alone, with an explicit note
that cost will not follow.

Reasonix also names a *provider entry* rather than a model -- `agent.before_start`
reports the provider name (for example "deepseek"), not a model id. The
sidecar resolves the actual model id from `config.toml`/`reasonix.toml`, and
an entry it cannot resolve lands as an unpriced row (the provider name doubling
as the model) rather than silently reporting zero cost.

Reasonix's own billing display exists but is never read: cost here is derived
from Tokenomics's own dated price table, the same as every other agent.
"""

from __future__ import annotations

import json

from onboarding.agent_configs import reasonix_settings
from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "reasonix"
LABEL = "Reasonix"

INSTALL_DIR = "/opt/tokenomics"
HOOK_PATH = f"{INSTALL_DIR}/cc_context.py"
PLUGIN_DIR = f"{INSTALL_DIR}/reasonix-tokenomics"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update Reasonix",
            docs_url="https://github.com/esengine/DeepSeek-Reasonix",
            command="npm install -g reasonix",
        ),
        steps=[
            Step(
                id="install",
                title="Install Reasonix",
            ),
            Step(
                id="hook",
                title=f"Place the hook and the Tokenomics plugin under {INSTALL_DIR}",
                detail=(f"{HOOK_PATH} and {PLUGIN_DIR} -- the same location the other agents use."),
            ),
            Step(
                id="plugin",
                title="Install the Tokenomics plugin",
                detail=(
                    "Installs the git-context hooks and the usage helper together. Reasonix's "
                    "install preview shows a FULL TRUST block for any plugin with a runtime -- "
                    "the install itself is the authorization, there is no second confirmation "
                    "prompt -- and the helper it names is observation-only standard-library "
                    "Python, readable at the path shown."
                ),
                snippet_id="plugin-install",
            ),
            Step(
                id="settings",
                title="Or add hooks only",
                detail=(
                    "Line attribution only. Reasonix's own hook payloads carry no token counts, "
                    "so this path alone produces no cost -- for that you need the plugin above."
                ),
                snippet_id="settings-json",
            ),
            Step(
                id="first-session",
                title="Run one Reasonix session",
            ),
        ],
        snippets=[
            Snippet(
                id="plugin-install",
                label="Recommended",
                language="bash",
                content=_plugin_install_shell(context),
            ),
            Snippet(
                id="settings-json",
                label="Hooks only",
                language="json",
                content=json.dumps(reasonix_settings(HOOK_PATH), indent=2) + "\n",
            ),
        ],
        verify=Verify(command='reasonix run --auto -p "say hello"', endpoint=context.verify_url),
        notes=[
            "Reasonix has no OpenTelemetry. Usage arrives through its extension protocol's "
            "`provider.response` event, observed by the sidecar this plugin installs -- not "
            "through an OTLP exporter, because Reasonix has none.",
            "Reasonix's own billing figures are never read. Cost is derived from Tokenomics's own "
            "dated price table, the same as every other agent.",
            "REASONIX_HOME relocates settings.json and the installed plugin state together, so "
            "moving one machine's Reasonix home does not split the hook config from the plugin.",
            "Reasonix does not read .claude/settings.json hooks, so a machine that also runs "
            "Claude Code will not double-report from this plugin.",
            "Reasonix's agent.before_start event names a provider entry, not a model id -- the "
            "sidecar resolves the model from config.toml/reasonix.toml, and an entry it cannot "
            "resolve lands unpriced (the provider name doubling as the model) rather than "
            "reporting zero.",
        ],
    )


def _plugin_install_shell(context: SetupContext) -> str:
    return (
        f"export TOKENOMICS_ENDPOINT={context.endpoint}\n"
        f"export TOKENOMICS_TOKEN={context.ingest_key}\n"
        f"export TOKENOMICS_HOOK_PATH={HOOK_PATH}\n"
        f"reasonix plugin install {PLUGIN_DIR} --yes\n"
    )
