"""One hook, four CLIs.

Codex and Copilot CLI implement Claude Code's hook protocol field for field, and
Cursor sends the same events under different names for the session and the
working directory. So the interesting claims are not "does it parse" but:

  * attribution must not depend on the tool payload naming the file, because
    Codex's `apply_patch` payload is an opaque patch envelope and a shell edit
    names nothing at all;
  * a broken before/after pair must claim nothing rather than hand the agent
    every uncommitted line the developer already had;
  * the agent identity must survive to the row, or two CLIs in one team become
    one indistinguishable number.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "hooks"))
import cc_context as hook


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_LINE_ATTRIBUTION", "1")
    monkeypatch.setattr(hook, "SNAPSHOT_PATH", tmp_path / "snap.json")

    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", ".")
    git(work, "config", "user.email", "t@t.t")
    git(work, "config", "user.name", "T")
    (work / "app.py").write_text("l1\nl2\nl3\nl4\nl5\nl6\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "init")
    return work


def payload(agent, event, cwd, **extra):
    """A payload in whatever shape that agent actually sends."""
    if agent == "reasonix":
        # Reasonix's native hook payload renames session_id/hook_event_name/
        # tool_name and nothing else -- a rename, same as Cursor's, not an
        # adapter with its own event vocabulary.
        return {
            "event": event,
            "sessionId": "sess-1",
            "cwd": str(cwd),
            "toolName": "write_file",
            "toolArgs": {},
            "turn": 1,
            **extra,
        }
    if agent == "dsh":
        return {
            "session_id": "sess-1",
            "cwd": str(cwd),
            "hook_event_name": event,
            "tool_name": "write",
            "tool_input": {},
            **extra,
        }
    if agent == "cursor":
        # Cursor names the session and directory differently and lower-cases
        # the event. Everything else about the event is identical.
        return {
            "conversation_id": "conv-1",
            "workspace_roots": [str(cwd)],
            "hook_event_name": event[0].lower() + event[1:],
            "tool_name": "Write",
            "tool_input": {},
            **extra,
        }
    if agent == "codex":
        # Codex hands the hook the raw patch envelope: no file_path anywhere.
        return {
            "session_id": "sess-1",
            "turn_id": "t1",
            "cwd": str(cwd),
            "hook_event_name": event,
            "tool_name": "apply_patch",
            "tool_input": {"input": "*** Begin Patch\n*** Update File: app.py\n"},
            "tool_use_id": "tu1",
            **extra,
        }
    if agent == "qwen_code":
        # Qwen Code already names its tool hooks PreToolUse/PostToolUse --
        # only its session-boundary events (session.start/session.end,
        # exercised separately, not by this helper) need an alias.
        return {
            "session_id": "sess-1",
            "cwd": str(cwd),
            "hook_event_name": event,
            "tool_name": "run_shell_command",
            "tool_input": {},
            **extra,
        }
    if agent == "gemini_cli":
        # Gemini CLI's own tool-hook events are BeforeTool/AfterTool, not
        # PreToolUse/PostToolUse -- everything else already matches our field
        # names verbatim (confirmed against a real hook invocation's stdin).
        gemini_event = {"PreToolUse": "BeforeTool", "PostToolUse": "AfterTool"}.get(event, event)
        return {
            "session_id": "sess-1",
            "cwd": str(cwd),
            "hook_event_name": gemini_event,
            "tool_name": "run_shell_command",
            "tool_input": {},
            **extra,
        }
    if agent == "kimi_cli":
        # Kimi CLI's hook payload matches Claude Code's field names exactly
        # (verified against MoonshotAI/kimi-cli's own hooks/events.py) -- no
        # rename needed at all, unlike every other agent in this file.
        return {
            "session_id": "sess-1",
            "cwd": str(cwd),
            "hook_event_name": event,
            "tool_name": "WriteFile",
            "tool_input": {},
            **extra,
        }
    if agent == "goose":
        # Goose sends `event` (already falls through the same rename Reasonix
        # uses) and `working_dir` in place of `cwd` -- everything else
        # (session_id, tool_name, tool_input) already matches our field names
        # verbatim, per goose's own hooks.md.
        return {
            "event": event,
            "session_id": "sess-1",
            "working_dir": str(cwd),
            "tool_name": "developer__write",
            "tool_input": {},
            **extra,
        }
    return {
        "session_id": "sess-1",
        "cwd": str(cwd),
        "hook_event_name": event,
        "tool_name": "str_replace",
        "tool_input": {},
        **extra,
    }


@pytest.mark.parametrize(
    "agent",
    [
        "claude_code",
        "codex",
        "copilot",
        "cursor",
        "dsh",
        "reasonix",
        "gemini_cli",
        "qwen_code",
        "goose",
        "kimi_cli",
    ],
)
def test_every_agent_gets_line_exact_attribution(repo, monkeypatch, agent):
    monkeypatch.setenv("TOKENOMICS_AGENT", agent)

    # A line the developer wrote before the agent ran. It must stay theirs.
    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nl5\nl6\n")
    assert hook.build_record(payload(agent, "PreToolUse", repo), phase="snapshot") is None

    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nAGENT\nl6\n")
    record = hook.build_record(payload(agent, "PostToolUse", repo), phase="settle")

    assert record["tool"] == agent
    assert record["edits"] == [{"path": "app.py", "lines": [[5, 5]]}]


def test_reasonix_native_payload_is_renamed_not_adapted(repo, monkeypatch):
    """Reasonix's own field names (`sessionId`/`event`/`toolName`) must resolve
    to the same attribution as everyone else's -- normalize_payload renames
    them, it does not need a Reasonix-specific code path anywhere else in the
    hook.
    """
    monkeypatch.setenv("TOKENOMICS_AGENT", "reasonix")

    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nl5\nl6\n")
    assert hook.build_record(payload("reasonix", "PreToolUse", repo), phase="snapshot") is None

    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nAGENT\nl6\n")
    record = hook.build_record(payload("reasonix", "PostToolUse", repo), phase="settle")

    assert record["tool"] == "reasonix"
    assert record["edits"] == [{"path": "app.py", "lines": [[5, 5]]}]


def test_gemini_cli_tool_hook_names_are_aliased_not_adapted(repo, monkeypatch):
    """Gemini CLI's BeforeTool/AfterTool must resolve to the same attribution
    as PreToolUse/PostToolUse -- GEMINI_CLI_EVENT_ALIASES renames the event
    name, it does not need a Gemini-CLI-specific branch anywhere else in
    build_record (in particular the `event in ("PostToolUse", ...)` check
    that decides whether a tool_name/paths get recorded at all).
    """
    monkeypatch.setenv("TOKENOMICS_AGENT", "gemini_cli")

    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nl5\nl6\n")
    assert hook.build_record(payload("gemini_cli", "PreToolUse", repo), phase="snapshot") is None

    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nAGENT\nl6\n")
    record = hook.build_record(payload("gemini_cli", "PostToolUse", repo), phase="settle")

    assert record["tool"] == "gemini_cli"
    assert record["tool_name"] == "run_shell_command"
    assert record["edits"] == [{"path": "app.py", "lines": [[5, 5]]}]


def test_qwen_code_session_boundary_names_are_aliased_not_adapted(repo, monkeypatch):
    """Qwen Code's session.start/session.end (dotted lowercase, per its own
    docs) must resolve to SessionStart/SessionEnd -- the event names
    ALWAYS_EMIT checks for verbatim -- via QWEN_CODE_EVENT_ALIASES, same
    treatment as Gemini CLI's tool-hook rename above.
    """
    monkeypatch.setenv("TOKENOMICS_AGENT", "qwen_code")

    record = hook.build_record(
        {
            "session_id": "sess-1",
            "cwd": str(repo),
            "hook_event_name": "session.start",
        }
    )
    assert record is not None
    assert record["tool"] == "qwen_code"
    assert record["event"] == "SessionStart"


def test_goose_working_dir_is_renamed_not_adapted(repo, monkeypatch):
    """Goose's `working_dir` must resolve to the same attribution as
    everyone else's `cwd` -- normalize_payload renames it, it does not need a
    Goose-specific code path anywhere else in the hook. Goose's event names
    (PreToolUse/PostToolUse/SessionStart/SessionEnd) already match Claude
    Code's, so this is the only rename Goose needs at all.
    """
    monkeypatch.setenv("TOKENOMICS_AGENT", "goose")

    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nl5\nl6\n")
    assert hook.build_record(payload("goose", "PreToolUse", repo), phase="snapshot") is None

    (repo / "app.py").write_text("l1\nHUMAN\nl3\nl4\nAGENT\nl6\n")
    record = hook.build_record(payload("goose", "PostToolUse", repo), phase="settle")

    assert record["tool"] == "goose"
    assert record["tool_name"] == "developer__write"
    assert record["edits"] == [{"path": "app.py", "lines": [[5, 5]]}]


def test_a_shell_edit_is_attributed_even_though_no_payload_names_the_file(repo, monkeypatch):
    """The case that forced the design.

    An agent editing through `sed -i` in a Bash call puts the filename inside a
    command string and nowhere the hook could read it. Reading the worktree back
    from git is what makes this attributable at all.
    """
    monkeypatch.setenv("TOKENOMICS_AGENT", "codex")
    shell = payload("codex", "PreToolUse", repo)
    shell["tool_name"] = "shell"
    shell["tool_input"] = {"command": "sed -i 's/^l3$/PATCHED/' app.py"}
    hook.build_record(shell, phase="snapshot")

    (repo / "app.py").write_text("l1\nl2\nPATCHED\nl4\nl5\nl6\n")
    settle = dict(shell, hook_event_name="PostToolUse")
    record = hook.build_record(settle, phase="settle")

    assert record["edits"] == [{"path": "app.py", "lines": [[3, 3]]}]


def test_a_file_the_agent_created_is_claimed_in_full(repo, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_AGENT", "opencode")
    hook.build_record(payload("copilot", "PreToolUse", repo), phase="snapshot")

    (repo / "fresh.py").write_text("a\nb\nc\n")
    record = hook.build_record(payload("copilot", "PostToolUse", repo), phase="settle")

    assert record["edits"] == [{"path": "fresh.py", "lines": [[1, 3]]}]


def test_a_file_already_there_untracked_is_never_claimed(repo, monkeypatch):
    """It existed before the agent ran, so there is no basis for claiming it."""
    monkeypatch.setenv("TOKENOMICS_AGENT", "codex")
    (repo / "notes.txt").write_text("mine\nalso mine\n")

    hook.build_record(payload("codex", "PreToolUse", repo), phase="snapshot")
    (repo / "app.py").write_text("l1\nl2\nl3\nl4\nl5\nAGENT\n")
    record = hook.build_record(payload("codex", "PostToolUse", repo), phase="settle")

    assert [e["path"] for e in record["edits"]] == ["app.py"]


def test_a_settle_without_its_snapshot_claims_nothing(repo, monkeypatch):
    """A half-configured hook must under-report, never over-report."""
    monkeypatch.setenv("TOKENOMICS_AGENT", "copilot")
    (repo / "app.py").write_text("l1\nDEVELOPERS UNCOMMITTED WORK\nl3\nl4\nl5\nl6\n")

    record = hook.build_record(payload("copilot", "PostToolUse", repo), phase="settle")
    assert "edits" not in record


def test_an_unrecognised_agent_does_not_open_a_slice_of_its_own(repo, monkeypatch):
    """The hook runs on a laptop, so its claim about identity is not trusted."""
    monkeypatch.setenv("TOKENOMICS_AGENT", "definitely-not-an-agent")
    record = hook.build_record(payload("copilot", "SessionStart", repo))
    assert record["tool"] == "claude_code"


def test_the_snapshot_is_dropped_once_settled(repo, monkeypatch):
    """Otherwise a stale snapshot bleeds one session's edits into the next."""
    monkeypatch.setenv("TOKENOMICS_AGENT", "codex")
    hook.build_record(payload("codex", "PreToolUse", repo), phase="snapshot")
    (repo / "app.py").write_text("l1\nl2\nl3\nl4\nl5\nAGENT\n")
    hook.build_record(payload("codex", "PostToolUse", repo), phase="settle")

    (repo / "app.py").write_text("l1\nl2\nl3\nl4\nl5\nAGENT AGAIN\n")
    second = hook.build_record(payload("codex", "PostToolUse", repo), phase="settle")
    assert "edits" not in second
