"""Goose (github.com/block/goose): hooks for attribution, cost from usage spans.

Verified against the real, published source (block/goose v1.48.0, both the
release binary and `crates/goose/src/`), not just its docs:

- **OTLP.** `crates/goose/src/otel/otlp.rs` builds tracer/meter/logger
  providers straight from the standard `OTEL_EXPORTER_OTLP_ENDPOINT` (plus the
  per-signal `_TRACES_ENDPOINT`/`_LOGS_ENDPOINT`/`_METRICS_ENDPOINT` and
  `OTEL_TRACES_EXPORTER`/`OTEL_LOGS_EXPORTER`/`OTEL_METRICS_EXPORTER`
  overrides) -- genuinely "native shape" at the wire-protocol level, no vendor
  quirks to normalise.
- **But the signal that carries cost is a trace SPAN, not a log event --
  confirmed by capturing a real export, not just reading source.** Running
  the published binary against a fake OTLP collector
  (`test_goose_container.py`) shows a `stream_response_from_provider` span
  (from `crates/goose/src/agents/reply_parts.rs`, the code path `goose run`
  actually takes) carrying OpenTelemetry GenAI semantic-convention attributes
  straight off the wire: `gen_ai.provider.name`, `gen_ai.request.model`,
  `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`,
  `gen_ai.usage.cache_read.input_tokens`. (The interactive `goose session`
  path builds an equivalent span named literally `"chat"` instead --
  `crates/goose/src/agents/state_machine/ops_llm.rs::chat_span` -- same
  attribute vocabulary, different span name depending which internal code
  path ran. Only `goose run` has been captured live; `goose session` is a
  documented-source claim, not yet confirmed the same way.) Resource:
  `service.name=goose`, `service.namespace=goose`; scope: `goose`. There is
  no log event or metric carrying this per-request data at all -- see below.
- **Tokenomics decodes that span through the dialect seam** (`otlp/decode.py::
  decode_traces` -> `otlp/dialects/goose.py`): the `stream_response_from_provider`
  span becomes a canonical `goose.api_request` event, priced from Tokenomics's own
  book for the provider the span names. Only the handful of GenAI attributes
  are read; prompt-bearing span attributes never survive the boundary.
- **The `goose.*`-prefixed metrics and log events that do exist fire more
  broadly than a first read of `scheduler.rs` suggests** -- a real captured
  `goose run` (not a scheduled/recipe run at all) emits
  `goose.session_starts`/`goose.tool_calls`/`goose.session_completions`/
  `goose.session_duration_ms`/`goose.session_tokens` as both OTLP metrics and
  log events (`goose-cli/src/cli.rs` and `goose-cli/src/session/mod.rs`, a
  different emission site than the scheduler's). What makes them still
  useless for billing is not when they fire but what they carry: session-wide
  totals with no model, no provider and no per-request breakdown
  (`goose.session_tokens` is one number for the whole session), and every
  captured log record's own `event_name` *field* is a Rust source location
  (`"event crates/goose-cli/src/cli.rs:2311"`, the same pattern
  `docs/adding-an-agent.md` documents for Codex) rather than anything
  `enrich.TOOL_BY_EVENT_PREFIX` could match on -- two independent reasons a
  dialect would have nothing to normalise even before the missing
  model/provider is considered.
- **Hooks are real and verified live**, not just from docs: Goose implements
  the Open Plugins hooks specification (`documentation/docs/guides/
  context-engineering/hooks.md`), and a plugin directory
  (`plugin.json` + `hooks/hooks.json`, discovered from
  `~/.agents/plugins/<name>/`) gets `PreToolUse`/`PostToolUse`/`SessionStart`/
  `SessionEnd` events with `session_id`/`tool_name`/`tool_input` matching
  Claude Code's own field names verbatim, and only `working_dir` in place of
  `cwd` -- confirmed against a real hook invocation's stdin in
  `backend/tests/agent_e2e/test_goose_container.py`, run against the actual
  published Linux binary. Git/session/PR attribution and derived cost are both
  verified end to end in that test.
"""

from __future__ import annotations

import json

from onboarding.agent_configs import GOOSE_PLUGIN_MANIFEST, goose_hooks
from onboarding.agents.base import (
    AgentDescriptor,
    Install,
    SetupContext,
    Snippet,
    Step,
    Verify,
)

KEY = "goose"
LABEL = "Goose"

INSTALL_DIR = "/opt/tokenomics"
HOOK_PATH = f"{INSTALL_DIR}/hooks/cc_context.py"
PLUGIN_DIR_NAME = "tokenomics"


def build(context: SetupContext) -> AgentDescriptor:
    return AgentDescriptor(
        key=KEY,
        label=LABEL,
        supported=True,
        install=Install(
            label="Install or update Goose",
            docs_url="https://github.com/block/goose",
            command="curl -fsSL https://github.com/block/goose/releases/download/stable/"
            "download_cli.sh | CONFIGURE=false bash",
        ),
        steps=[
            Step(id="install", title="Install Goose"),
            Step(
                id="otel-env",
                title="Export the OTLP endpoint and auth header",
                detail=(
                    "Goose speaks plain OTLP -- OTEL_EXPORTER_OTLP_ENDPOINT and "
                    "OTEL_EXPORTER_OTLP_HEADERS are enough, no config file. Usage arrives "
                    "on trace spans and is priced from Tokenomics's own book."
                ),
                snippet_id="shell",
            ),
            Step(
                id="plugin",
                title=(
                    "Install the Tokenomics hooks plugin under "
                    f"~/.agents/plugins/{PLUGIN_DIR_NAME}/"
                ),
                detail=(
                    f"Two files: plugin.json and hooks/hooks.json. Copy both from {INSTALL_DIR} "
                    "or render them from the snippets below."
                ),
                snippet_id="plugin-json",
            ),
            Step(id="first-session", title="Run one Goose session"),
        ],
        snippets=[
            Snippet(
                id="shell",
                label="Shell (OTLP endpoint + auth header)",
                language="bash",
                content=_shell_env(context),
            ),
            Snippet(
                id="plugin-json",
                label="plugin.json",
                language="json",
                content=_dump(GOOSE_PLUGIN_MANIFEST),
            ),
            Snippet(
                id="hooks-json",
                label="hooks/hooks.json",
                language="json",
                content=_dump(goose_hooks(HOOK_PATH)),
            ),
        ],
        verify=Verify(
            # The second half self-diagnoses the hook this smoke command
            # cannot: a reply only proves Goose itself runs, not that the
            # hooks plugin's PreToolUse/PostToolUse entries ever reach this
            # file.
            command=(
                f'goose run --no-session -t "hello from Tokenomics" && python3 {HOOK_PATH} --doctor'
            ),
            endpoint=context.verify_url,
        ),
        notes=[
            "Goose's per-request usage (tokens, model, provider) rides on an OTLP trace "
            "span; Tokenomics decodes exactly that span into a billed request and derives cost "
            "from its own dated price book -- Goose itself reports no cost figure.",
            "The lifecycle metrics Goose does export (goose.session_starts, "
            "goose.session_tokens, ...) cannot substitute for the missing per-request signal: "
            "they are session-wide totals with no model or provider attached, not one figure "
            "per request.",
            "Traces are the one signal that matters here: leave OTEL_TRACES_EXPORTER "
            "enabled. The log and metric exporters are harmless but carry nothing billable.",
            "Hooks are independent of the OTLP path and fully work -- verified "
            "against the real, published Goose binary in a container end-to-end test.",
        ],
    )


def _shell_env(context: SetupContext) -> str:
    return (
        f"export OTEL_EXPORTER_OTLP_ENDPOINT={context.endpoint}\n"
        f"export OTEL_EXPORTER_OTLP_HEADERS={_shell_quote(_headers(context))}\n"
    )


def _headers(context: SetupContext) -> str:
    return f"Authorization=Bearer {context.ingest_key}"


def _dump(value: dict) -> str:
    return json.dumps(value, indent=2) + "\n"


def _shell_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"
