"""The generated hook config, per agent.

Both halves of the before/after pair must cover the same tools. If the snapshot
half is narrower than the settle half, a tool in the gap settles against
whatever snapshot happened to be lying around and attributes a developer's
uncommitted work to the agent -- with no error anywhere.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from onboarding.agent_configs import CONFIG_PATHS, hook_config, reasonix_settings


@pytest.mark.parametrize("agent", sorted(CONFIG_PATHS))
def test_both_phases_are_configured_over_the_same_tools(agent):
    hooks = hook_config(agent, "/opt/tokenomics/cc_context.py")["hooks"]

    matchers = {
        entry["matcher"]
        for name, groups in hooks.items()
        for entry in groups
        if "matcher" in entry and name.lower().endswith("tooluse")
    }
    assert len(matchers) == 1, f"{agent}: snapshot and settle cover different tools"


@pytest.mark.parametrize("agent", sorted(CONFIG_PATHS))
def test_the_generated_file_has_no_top_level_keys_besides_hooks(agent):
    """Codex's hooks.json parser is a strict schema (`description`/`hooks`
    only) confirmed against the real, pinned CLI: an extra top-level
    `version` key -- present here until it was found breaking the real
    binary -- failed to parse at all, and Codex silently treats a hooks file
    it cannot parse as "no hooks configured" rather than erroring loudly.
    """
    config = hook_config(agent, "/opt/tokenomics/cc_context.py")
    assert set(config) <= {"description", "hooks"}


@pytest.mark.parametrize("agent", sorted(CONFIG_PATHS))
def test_each_phase_is_named_exactly_once(agent):
    hooks = hook_config(agent, "/opt/tokenomics/cc_context.py")["hooks"]
    phases = [
        arg
        for groups in hooks.values()
        for entry in groups
        for handler in entry["hooks"]
        for arg in handler["args"]
        if arg in ("snapshot", "settle")
    ]
    assert sorted(phases) == ["settle", "snapshot"]


@pytest.mark.parametrize("agent", sorted(CONFIG_PATHS))
def test_the_agent_names_itself_to_the_hook(agent):
    """Codex and Copilot send byte-identical payloads, so nothing else can."""
    hooks = hook_config(agent, "/opt/tokenomics/cc_context.py")["hooks"]
    for groups in hooks.values():
        for entry in groups:
            for handler in entry["hooks"]:
                args = handler["args"]
                assert args[args.index("--agent") + 1] == agent


def test_an_unknown_agent_is_refused_rather_than_guessed_at():
    with pytest.raises(ValueError):
        hook_config("aider", "/opt/tokenomics/cc_context.py")


# ---------------------------------------------------------------------------
# Reasonix: flat settings.json shape, not routed through hook_config/CONFIG_PATHS.
# ---------------------------------------------------------------------------


def test_reasonix_is_not_in_config_paths():
    """Reasonix's settings.json shape is flat, not the nested matcher/hooks[]
    groups the parametrised tests above assume -- see agent_configs.py's
    module docstring. Adding it to CONFIG_PATHS would silently break those
    tests' shape assumptions rather than fail loudly."""
    assert "reasonix" not in CONFIG_PATHS


def test_reasonix_settings_cover_both_phases_over_the_same_tools():
    hooks = reasonix_settings("/opt/tokenomics/cc_context.py")["hooks"]

    matchers = {entry["match"] for entry in hooks["PreToolUse"] + hooks["PostToolUse"]}
    assert len(matchers) == 1, "snapshot and settle cover different tools"


def test_reasonix_settings_name_the_agent():
    hooks = reasonix_settings("/opt/tokenomics/cc_context.py")["hooks"]

    for phase in ("PreToolUse", "PostToolUse", "SessionStart", "SessionEnd"):
        for entry in hooks[phase]:
            assert "--agent reasonix" in entry["command"]

    phases = [
        arg
        for phase in ("PreToolUse", "PostToolUse")
        for entry in hooks[phase]
        for arg in entry["command"].split()
        if arg in ("snapshot", "settle")
    ]
    assert sorted(phases) == ["settle", "snapshot"]


REASONIX_MANIFEST_PATH = (
    Path(__file__).resolve().parents[2]
    / "agent"
    / "adapters"
    / "reasonix-tokenomics"
    / "reasonix-plugin.json"
)


def test_reasonix_manifest_is_v2_exec_form_and_observation_only():
    manifest = json.loads(REASONIX_MANIFEST_PATH.read_text())

    assert manifest["apiVersion"] == "reasonix.io/plugin/v2"

    hooks = manifest["hooks"]
    pre_match = {entry["match"] for entry in hooks["PreToolUse"]}
    post_match = {entry["match"] for entry in hooks["PostToolUse"]}
    assert pre_match == post_match, "snapshot and settle cover different tools"

    for phase_entries in hooks.values():
        for entry in phase_entries:
            # Exec form (a literal argv), never a shell string -- Reasonix
            # never interprets a plugin hook command through a shell.
            assert "args" in entry

    runtime = manifest["runtime"]
    assert runtime["required"] is False
    assert set(runtime["intercepts"]) == {
        "agent.before_start",
        "provider.request",
        "provider.response",
        "session.start",
        "session.end",
        "tool.before",
        "tool.after",
    }
    assert runtime["capabilities"] == ["interceptors"]
    assert runtime["replaces"] == []
