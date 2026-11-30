"""Per-agent hook configuration.

Four CLIs, one hook. Codex and Copilot CLI implement Claude Code's hook
protocol field for field -- Codex's implementation is literally called
`ClaudeHooksEngine` -- so all three take the same command and differ only in
where the file lives and how the event names are spelled. Cursor sends the same
events with the same tool fields but names the session `conversation_id` and the
directory `workspace_roots`; the hook renames those on arrival.

OpenCode is the exception and is absent here: it loads JavaScript plugins in
process rather than spawning hooks, so it is served by
`agent/adapters/opencode-tokenomics.js` instead of a config file.

Gemini CLI is also absent from `hook_config`/`CONFIG_PATHS`: it speaks
Claude's nested `{"matcher": ..., "hooks": [...]}` groups and its hook payload
already uses our own field names verbatim (`session_id`, `cwd`,
`hook_event_name`, `tool_name`, `tool_input` -- confirmed by dumping a real
hook invocation's stdin), but two things still keep it out of the shared
shape: its `hooks` block lives inside `~/.gemini/settings.json`, the same file
as its telemetry config, rather than a dedicated hooks file `hook_config`
could own outright; and each hook entry's `command` is one shell string
(`"python3 /path --agent gemini_cli --phase snapshot"`) rather than a program
plus an argv array. Its own tool-hook event names are also `BeforeTool`/
`AfterTool`, not `PreToolUse`/`PostToolUse` -- `cc_context.normalize_payload`
aliases them back so `build_record`'s `PostToolUse` check still fires. Its own
generator, `gemini_cli_hooks`, produces just the `hooks` object;
`onboarding/agents/gemini_cli.py` merges it into the full settings.json
alongside telemetry.

Goose (github.com/block/goose) is also absent from `hook_config`/`CONFIG_PATHS`:
it follows the Open Plugins hooks specification, which groups hooks the same
way Claude's own shape does (`{"matcher": ..., "hooks": [...]}`) but, like
Gemini CLI and Reasonix, wants one shell string per `command` rather than a
program plus an argv array. It also has no single hooks *file* -- a plugin is
a directory (`plugin.json` manifest plus `hooks/hooks.json`) discovered from
`~/.agents/plugins/<name>/`, not a JSON blob merged into an existing settings
file the way Gemini CLI's and Qwen Code's hooks are. `goose_hooks` renders
just the `hooks/hooks.json` content; `GOOSE_PLUGIN_MANIFEST` is the
accompanying `plugin.json`. Goose's own tool-hook event names are already
Claude's spelling (`PreToolUse`/`PostToolUse`/`SessionStart`/`SessionEnd`,
confirmed against goose's own hooks.md) -- no alias needed in
`cc_context.normalize_payload`, unlike Gemini CLI or Qwen Code.

Kimi CLI (github.com/MoonshotAI/kimi-cli) is also absent from
`hook_config`/`CONFIG_PATHS`: its hook payload (`src/kimi_cli/hooks/
events.py`) is a byte-for-byte match for Claude Code's own field names
(`session_id`/`cwd`/`hook_event_name`/`tool_name`/`tool_input`) -- the only
CLI in this file that needs no rename in `cc_context.normalize_payload` at
all -- but its config file is TOML (`~/.kimi/config.toml`), not JSON, and its
hook schema is a flat `[[hooks]]` array of tables (`event`, `command`,
`matcher`, `timeout`), one hook per entry, rather than Claude's nested
`{"matcher": ..., "hooks": [...]}` groups. `kimi_cli_hooks` renders the
`[[hooks]]` blocks as TOML text to paste into an existing config.toml, since
Python's standard library can read TOML (`tomllib`) but not write it and
there is nothing else in this file's config.toml to manage or merge with.
Kimi CLI also has no OpenTelemetry export and no in-process
plugin/interceptor mechanism the way Reasonix's extension protocol does, but
it does persist a `wire.jsonl` transcript per session with token usage in it
(`src/kimi_cli/session.py`) -- `kimi_cli_hooks` wires a `Stop`/`SessionEnd`
hook to `agent/adapters/kimi-cli-tokenomics/bin/tokenomics-kimi-cli-sidecar.py`, which
reads that file rather than intercepting anything, alongside the usual
`cc_context.py` hook for git/session attribution.

Reasonix is also absent from `hook_config`/`CONFIG_PATHS`, for a different
reason than OpenCode's: it does speak a settings.json hook file, but the
shape is flat (`{"hooks": {"<Event>": [{"match", "command", "timeout"}]}}`,
one command string per entry) rather than Claude's nested
`{"matcher": ..., "hooks": [...]}` groups, and `command` is a single shell
string ("python3 /path --agent reasonix ...") rather than a program plus an
argv array. Forcing it through the shared shape here would either break the
parametrised tests in test_agent_hook_configs.py (which assume the nested
form) or silently produce a settings.json Reasonix cannot parse. It gets its
own generator, `reasonix_settings`, below. The plugin route -- the one Tokenomics
actually recommends, see onboarding/agents/reasonix.py -- does not go through
either shape; it ships as `agent/adapters/reasonix-tokenomics/`, a v2 plugin
manifest in Reasonix's own exec-form hook shape plus a runtime sidecar for
token usage, which the settings.json path cannot carry at all (see the note
in `onboarding/agents/reasonix.py` on why: Reasonix hook payloads carry no
usage).

What is deliberately NOT here is the telemetry half. Codex and Copilot CLI both
export OTLP natively and need only endpoint and headers, which the onboarding
flow already emits. Cursor exports nothing per-machine, so its cost side has to
come from the vendor's admin API -- see connectors/. Line attribution and cost
are independent: a Cursor developer gets exact line attribution from this hook
whether or not the cost connector is configured.
"""

from __future__ import annotations

# Where each agent reads user-level hook configuration from.
CONFIG_PATHS = {
    "codex": "~/.codex/hooks.json",
    "copilot": "~/.copilot/hooks.json",
    "cursor": "~/.cursor/hooks.json",
}

# Reasonix's own settings.json path (not in CONFIG_PATHS -- see module docstring).
REASONIX_SETTINGS_PATH = "~/.reasonix/settings.json"

# Gemini CLI's settings.json path (not in CONFIG_PATHS -- it also carries
# telemetry config, not just hooks; see module docstring).
GEMINI_CLI_SETTINGS_PATH = "~/.gemini/settings.json"

# Gemini CLI's own tool names for a call that can change the worktree
# (settingsSchema/tool registrations: `replace`, `write_file`,
# `run_shell_command`), confirmed against a real hook invocation.
_GEMINI_CLI_WRITE_MATCHER = "replace|write_file|run_shell_command"

# Qwen Code's settings.json path, following its Gemini CLI ancestry -- not
# verified against the real binary (see otlp/dialects/qwen_code.py).
QWEN_CODE_SETTINGS_PATH = "~/.qwen/settings.json"

# Assumed identical to Gemini CLI's own tool names -- Qwen Code is a fork
# that has not been run against a fake endpoint to confirm this.
_QWEN_CODE_WRITE_MATCHER = "replace|write_file|run_shell_command"

# Goose's own built-in "developer" extension tool names, read off
# `Tool::get_tools()` in the published source (crates/goose/src/agents/
# platform_extensions/developer/mod.rs: bare names "write"/"edit"/"shell",
# namespaced "<extension>__<tool>" per extension_manager.rs) rather than
# trusted from hooks.md's own worked example, which names a "text_editor"
# tool that does not exist in this source tree at all -- v1.48.0 has split
# it into separate write/edit tools. Confirmed live in
# test_goose_container.py against the real binary.
_GOOSE_WRITE_MATCHER = "developer__write|developer__edit|developer__shell"

# Kimi CLI's own built-in tool names (src/kimi_cli/tools/file/write.py's
# `WriteFile`, replace.py's `StrReplaceFile`, shell/__init__.py's `Shell` --
# each sets `name` as a class attribute, confirmed against the published
# source rather than trusted from the hooks doc's own worked example, which
# uses different names again).
_KIMI_CLI_WRITE_MATCHER = "WriteFile|StrReplaceFile|Shell"

# Same rationale as WRITE_MATCHERS below: both the snapshot and settle phase
# must cover the same set of file-modifying tools, or a tool in the gap
# settles against a stale snapshot and misattributes a developer's
# uncommitted work. Reasonix's own tool names (hook.go ~531-546).
_REASONIX_WRITE_MATCHER = "bash|write_file|edit_file|multi_edit|notebook_edit"

# Which tools can change the worktree. Both phases use the same set: a shell
# edit moves lines exactly like an edit tool does, and snapshotting one without
# the other leaves the pair unbalanced.
WRITE_MATCHERS = {
    # `exec_command` is confirmed against the pinned release in
    # backend/tests/containers/codex/Dockerfile; `shell` is kept alongside it
    # for any older Codex still running that name -- Codex's own tool surface
    # has moved before and the notes in onboarding/agents/codex.py already
    # warn it can move again, so this stays a union rather than a swap.
    "codex": "shell|exec_command|apply_patch|write_file|edit_file",
    "copilot": "str_replace|create|bash|shell|edit",
    "cursor": "Write|Edit|Shell|MultiEdit",
}

# Copilot lower-cases the first letter of every event name; Cursor does too.
# Codex keeps Claude Code's casing.
EVENT_NAMES = {
    "codex": ("PreToolUse", "PostToolUse", "SessionStart", "SessionEnd"),
    "copilot": ("preToolUse", "postToolUse", "sessionStart", "sessionEnd"),
    "cursor": ("preToolUse", "postToolUse", "sessionStart", "sessionEnd"),
}


def hook_config(agent: str, hook_path: str, *, python: str = "python3") -> dict:
    """The hooks file for one agent, ready to write to CONFIG_PATHS[agent].

    No top-level `version` key: confirmed against the real, pinned Codex CLI
    (backend/tests/containers/codex/) that its hooks.json parser is a strict
    schema rejecting anything but `description`/`hooks` at the top level --
    `{"version": 1, ...}` failed to parse at all (`unknown field 'version'`),
    which silently drops every hook rather than erroring loudly, since Codex
    treats a broken hooks file as "no hooks configured" and carries on.
    """
    if agent not in CONFIG_PATHS:
        raise ValueError(f"no hook config for {agent!r}; known: {sorted(CONFIG_PATHS)}")

    pre, post, start, end = EVENT_NAMES[agent]
    matcher = WRITE_MATCHERS[agent]

    def entry(*extra: str) -> dict:
        return {
            "type": "command",
            "command": python,
            "args": [hook_path, "--agent", agent, *extra],
            "timeout": 10,
        }

    return {
        "hooks": {
            pre: [{"matcher": matcher, "hooks": [entry("--phase", "snapshot")]}],
            post: [{"matcher": matcher, "hooks": [entry("--phase", "settle")]}],
            start: [{"hooks": [entry()]}],
            end: [{"hooks": [entry()]}],
        },
    }


def reasonix_settings(hook_path: str, *, python: str = "python3") -> dict:
    """The settings.json hooks block for Reasonix, ready to write to
    REASONIX_SETTINGS_PATH.

    Not routed through `hook_config`: Reasonix's shape is flat
    (`{"match", "command", "timeout"}` per entry, no nested matcher/hooks[]
    group) and `command` is one shell string rather than a program plus an
    argv array, so it needs its own renderer rather than a fifth branch of
    the shared one. This is the "hooks only" fallback for a developer who
    wants line attribution without the plugin's usage sidecar -- see the
    `settings-json` snippet in onboarding/agents/reasonix.py.
    """
    command = f"{python} {hook_path} --agent reasonix"
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "match": _REASONIX_WRITE_MATCHER,
                    "command": f"{command} --phase snapshot",
                    "timeout": 4000,
                }
            ],
            "PostToolUse": [
                {
                    "match": _REASONIX_WRITE_MATCHER,
                    "command": f"{command} --phase settle",
                    "timeout": 10000,
                }
            ],
            "SessionStart": [{"command": command}],
            "SessionEnd": [{"command": command}],
        }
    }


def gemini_cli_hooks(hook_path: str, *, python: str = "python3") -> dict:
    """The `hooks` object for Gemini CLI, to be merged into the `hooks` key of
    GEMINI_CLI_SETTINGS_PATH alongside telemetry config -- see
    `onboarding/agents/gemini_cli.py`.

    Not routed through `hook_config`: Gemini CLI's group shape matches
    Claude's (`{"matcher": ..., "hooks": [...]}`), but `command` is one shell
    string rather than a program plus an argv array -- the same reason
    `reasonix_settings` needs its own renderer. `--phase` on the tool hooks is
    what makes snapshot/settle work regardless of Gemini CLI naming its tool
    hooks `BeforeTool`/`AfterTool` rather than `PreToolUse`/`PostToolUse`; the
    event *name* itself is aliased back in `cc_context.normalize_payload`.
    """
    command = f"{python} {hook_path} --agent gemini_cli"
    snapshot = {"type": "command", "command": f"{command} --phase snapshot", "timeout": 4000}
    settle = {"type": "command", "command": f"{command} --phase settle", "timeout": 10000}
    return {
        "hooks": {
            "BeforeTool": [{"matcher": _GEMINI_CLI_WRITE_MATCHER, "hooks": [snapshot]}],
            "AfterTool": [{"matcher": _GEMINI_CLI_WRITE_MATCHER, "hooks": [settle]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": command}]}],
            "SessionEnd": [{"hooks": [{"type": "command", "command": command}]}],
        }
    }


def qwen_code_hooks(hook_path: str, *, python: str = "python3") -> dict:
    """The `hooks` object for Qwen Code, to be merged into the `hooks` key of
    QWEN_CODE_SETTINGS_PATH alongside telemetry config -- see
    `onboarding/agents/qwen_code.py`.

    **Not verified against the real binary** -- see
    `otlp/dialects/qwen_code.py`'s module docstring. Modelled on
    `gemini_cli_hooks` (same settings.json-embedded shape, same one-shell-
    string command), but registered under Qwen Code's own documented tool
    hook names (`PreToolUse`/`PostToolUse`, already Claude's own spelling --
    no alias needed there) and session-boundary names
    (`session.start`/`session.end`, aliased back to `SessionStart`/
    `SessionEnd` in `cc_context.normalize_payload` via
    `QWEN_CODE_EVENT_ALIASES`).
    """
    command = f"{python} {hook_path} --agent qwen_code"
    snapshot = {"type": "command", "command": f"{command} --phase snapshot", "timeout": 4000}
    settle = {"type": "command", "command": f"{command} --phase settle", "timeout": 10000}
    return {
        "hooks": {
            "PreToolUse": [{"matcher": _QWEN_CODE_WRITE_MATCHER, "hooks": [snapshot]}],
            "PostToolUse": [{"matcher": _QWEN_CODE_WRITE_MATCHER, "hooks": [settle]}],
            "session.start": [{"hooks": [{"type": "command", "command": command}]}],
            "session.end": [{"hooks": [{"type": "command", "command": command}]}],
        }
    }


# goose plugin manifest (plugin.json), constant regardless of hook_path/python
# -- see onboarding/agents/goose.py for how it and goose_hooks() below are
# shipped together as the two files a plugin directory needs.
GOOSE_PLUGIN_MANIFEST = {
    "name": "tokenomics",
    "version": "0.1.0",
    "description": "Line attribution for Goose -- git context via the Open Plugins hooks spec.",
}


def goose_hooks(hook_path: str, *, python: str = "python3") -> dict:
    """The `hooks/hooks.json` content for a Goose plugin.

    Not routed through `hook_config`: Goose's hook groups nest the same way
    Claude's do (`{"matcher": ..., "hooks": [...]}`), but `command` is one
    shell string rather than a program plus an argv array -- the same reason
    `gemini_cli_hooks` needs its own renderer. Goose's own event names already
    match Claude's spelling exactly (confirmed against goose's own hooks.md),
    so -- unlike Gemini CLI or Qwen Code -- no alias is needed in
    `cc_context.normalize_payload`; only the `working_dir` field name is.
    """
    # Goose's own `timeout` field is documented in *seconds* (default 30),
    # unlike Reasonix's and Gemini CLI's near-identical-looking fields above,
    # which are milliseconds -- copying those values here would give the
    # snapshot hook 4000 seconds instead of 4.
    command = f"{python} {hook_path} --agent goose"
    snapshot = {"type": "command", "command": f"{command} --phase snapshot", "timeout": 4}
    settle = {"type": "command", "command": f"{command} --phase settle", "timeout": 10}
    return {
        "hooks": {
            "PreToolUse": [{"matcher": _GOOSE_WRITE_MATCHER, "hooks": [snapshot]}],
            "PostToolUse": [{"matcher": _GOOSE_WRITE_MATCHER, "hooks": [settle]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": command}]}],
            "SessionEnd": [{"hooks": [{"type": "command", "command": command}]}],
        }
    }


def kimi_cli_hook_entries(
    hook_path: str, sidecar_path: str, *, python: str = "python3"
) -> list[dict]:
    """The `[[hooks]]` entries for `~/.kimi/config.toml`, as structured data.

    Shaped like kimi-cli's own `HookDef` (`event`/`command`/`matcher`/
    `timeout`, `hooks/config.py`) -- one flat entry per hook, no nested
    matcher/hooks[] grouping the way Claude's or Goose's shape has. Returned
    as data rather than rendered TOML so a test can assert on the entries
    directly; `kimi_cli_hooks_toml` below renders the same entries the
    descriptor ships. Two `SessionEnd` entries are intentional: kimi-cli
    supports more than one hook per event, and cc_context.py (session/git
    attribution) and the usage sidecar (tokenomics-kimi-cli-sidecar.py) are
    independent concerns that both want a last chance to run before exit.

    `cc_context.py` also runs on `Stop`, found the hard way against the real
    binary: kimi-cli dispatches its own `PostToolUse` hook fire-and-forget
    (`asyncio.create_task`, never awaited -- `src/kimi_cli/soul/toolset.py`),
    so a short-lived `--print` session can exit before that hook's subprocess
    even starts, silently losing the one record that would otherwise resolve
    the repo and open a `SessionInterval`. `Stop`, unlike `PostToolUse`, is
    awaited before the turn ends (`src/kimi_cli/soul/kimisoul.py`), so a bare
    (no `--phase`) `cc_context.py` invocation here is a reliable backstop --
    `should_emit`'s branch/head_sha comparison still uploads it whenever the
    resolved repo state is new, same as any other event.
    """
    hook_command = f"{python} {hook_path} --agent kimi_cli"
    sidecar_command = f"{python} {sidecar_path}"
    return [
        {
            "event": "PreToolUse",
            "matcher": _KIMI_CLI_WRITE_MATCHER,
            "command": f"{hook_command} --phase snapshot",
            "timeout": 4,
        },
        {
            "event": "PostToolUse",
            "matcher": _KIMI_CLI_WRITE_MATCHER,
            "command": f"{hook_command} --phase settle",
            "timeout": 10,
        },
        {"event": "SessionStart", "command": hook_command},
        {"event": "SessionEnd", "command": hook_command},
        # Backstop for PostToolUse's fire-and-forget dispatch -- see the
        # docstring above.
        {"event": "Stop", "command": hook_command},
        # The sidecar reads new wire.jsonl lines after every turn (Stop) so
        # usage is uploaded promptly, and again at SessionEnd to catch
        # whatever a session's final turn wrote after the last Stop fired.
        {"event": "Stop", "command": sidecar_command},
        {"event": "SessionEnd", "command": sidecar_command},
    ]


def _toml_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def kimi_cli_hooks_toml(hook_path: str, sidecar_path: str, *, python: str = "python3") -> str:
    """Renders `kimi_cli_hook_entries()` as the `[[hooks]]` TOML blocks a
    developer pastes into their existing `~/.kimi/config.toml`.

    Hand-rendered rather than pulled from a TOML-writing dependency: Python's
    standard library reads TOML (`tomllib`) but does not write it, and there
    is nothing else in this config to merge with here -- `HookDef` has only
    four fields, all flat strings or an int.
    """
    blocks = []
    for entry in kimi_cli_hook_entries(hook_path, sidecar_path, python=python):
        lines = ["[[hooks]]", f"event = {_toml_string(entry['event'])}"]
        if "matcher" in entry:
            lines.append(f"matcher = {_toml_string(entry['matcher'])}")
        lines.append(f"command = {_toml_string(entry['command'])}")
        if "timeout" in entry:
            lines.append(f"timeout = {entry['timeout']}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"
