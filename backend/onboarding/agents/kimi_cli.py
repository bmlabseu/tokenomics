"""Kimi CLI (github.com/MoonshotAI/kimi-cli): shell hooks plus a usage sidecar.

Verified against the real, published source (MoonshotAI/kimi-cli 1.49.0):

- **No OpenTelemetry, no OTLP of any kind.** Its own "telemetry"
  (`src/kimi_cli/telemetry/`) is a proprietary product-analytics pipeline that
  posts to Moonshot's own `https://telemetry-logs.kimi.com/v1/event` --
  device/session ids and named events like `session_started`, nothing this
  product reads or wants.
- **Its hook payload is a byte-for-byte match for Claude Code's own field
  names** -- `session_id`/`cwd`/`hook_event_name`/`tool_name`/`tool_input`,
  confirmed against `src/kimi_cli/hooks/events.py`. No rename needed in
  `cc_context.normalize_payload` at all, the only agent in this codebase
  (besides Claude Code itself) for which that is true. But the payload
  carries no token counts, same gap Reasonix has.
- **A real usage record exists, just not exported anywhere.** Every session
  persists a `wire.jsonl` transcript (`src/kimi_cli/session.py`) containing a
  `StatusUpdate` message with token usage after each LLM step, in kosong's
  own `TokenUsage` shape. `agent/adapters/kimi-cli-tokenomics/bin/
  tokenomics-kimi-cli-sidecar.py` reads new lines from that file on a `Stop`/
  `SessionEnd` hook and emits them as OTLP -- a real usage source, read from
  disk rather than intercepted, because Kimi CLI has no interception point at
  all (unlike Reasonix's extension protocol).
- **Config is TOML** (`~/.kimi/config.toml`), with a flat `[[hooks]]` array
  (one hook per entry: `event`/`command`/`matcher`/`timeout`) rather than
  Claude's nested groups -- `onboarding.agent_configs.kimi_cli_hooks_toml`
  renders the blocks to paste in.
"""

from __future__ import annotations

from onboarding.agent_configs import kimi_cli_hook_entries, kimi_cli_hooks_toml
from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "kimi_cli"
LABEL = "Kimi CLI"

INSTALL_DIR = "/opt/tokenomics"
HOOK_PATH = f"{INSTALL_DIR}/hooks/cc_context.py"
SIDECAR_PATH = f"{INSTALL_DIR}/adapters/kimi-cli-tokenomics/bin/tokenomics-kimi-cli-sidecar.py"
CONFIG_PATH = "~/.kimi/config.toml"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update Kimi CLI",
            docs_url="https://github.com/MoonshotAI/kimi-cli",
            command="uv tool install --python 3.13 kimi-cli",
        ),
        steps=[
            Step(id="install", title="Install Kimi CLI"),
            Step(
                id="shell",
                title="Export the ingest endpoint and key",
                detail="Read by the sidecar; the hooks themselves take no environment variable.",
                snippet_id="shell",
            ),
            Step(
                id="hooks",
                title=f"Append the [[hooks]] blocks to {CONFIG_PATH}",
                detail=(
                    "Kimi CLI has no plugin system -- these are the same shell hooks every "
                    "other agent here uses, plus one wired to a usage sidecar since Kimi CLI's "
                    "own hook payload carries no token counts."
                ),
                snippet_id="hooks-toml",
            ),
            Step(id="first-session", title="Run one Kimi CLI session"),
        ],
        snippets=[
            Snippet(
                id="shell",
                label="Shell (endpoint + auth)",
                language="bash",
                content=_shell_env(context),
            ),
            Snippet(
                id="hooks-toml",
                label=f"Append to {CONFIG_PATH}",
                language="toml",
                content=kimi_cli_hooks_toml(HOOK_PATH, SIDECAR_PATH),
            ),
        ],
        verify=Verify(
            # The second half self-diagnoses the hook this smoke command
            # cannot: a reply only proves Kimi CLI itself runs, not that its
            # [[hooks]] blocks ever reach this file.
            command=f'kimi --print -p "hello from Tokenomics" && python3 {HOOK_PATH} --doctor',
            endpoint=context.verify_url,
        ),
        notes=[
            "Kimi CLI has no OpenTelemetry export. Usage comes from a sidecar that reads the "
            "wire.jsonl transcript Kimi CLI already writes per session -- not an OTLP exporter, "
            "because Kimi CLI has none.",
            "Model and provider are resolved once per sidecar invocation from "
            "~/.kimi/config.toml's default_model. A session that switches models mid-run with "
            "Kimi CLI's own /model command has every event attributed to the session-start "
            "model instead.",
            "Kimi CLI is being wound down in favour of Kimi Code "
            "(github.com/MoonshotAI/kimi-code), per the kimi-cli README's own notice. This "
            "integration targets the kimi-cli package that exists today; Kimi Code support is "
            "a separate follow-up once its own hook and telemetry surface is verified the same "
            "way.",
        ],
    )


def _shell_env(context: SetupContext) -> str:
    return (
        f"export TOKENOMICS_ENDPOINT={context.endpoint}\n"
        f"export TOKENOMICS_TOKEN={context.ingest_key}\n"
    )


def hook_entries(context: SetupContext) -> list[dict]:
    """Exposed so the container e2e test renders the same entries the
    descriptor ships -- see `docs/adding-an-agent.md` on using a descriptor's
    own rendering functions.
    """
    del context  # entries do not depend on tenant context, only on paths
    return kimi_cli_hook_entries(HOOK_PATH, SIDECAR_PATH)
