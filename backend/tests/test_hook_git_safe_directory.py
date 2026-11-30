"""cc_context.py self-heals git's "dubious ownership" refusal.

This is the actual root cause behind the Kimi CLI container test's "no
interval recorded for feature/tokenomics-e2e" flake -- found by instrumenting a
real container run, not assumed. It has nothing to do with GIT_TIMEOUT_S or
concurrent dispatch: a freshly bind-mounted worktree owned by a different uid
than the one running this hook makes git refuse every command with exit 128
and "detected dubious ownership" from the very first call, and -- unhandled
-- that failure is identical and permanent for the rest of the session, not
occasional. `_git` now applies git's own documented remedy (`git config
--global --add safe.directory <path>`, using the exact path git names in its
own error text) once per offending path per process and retries the call
that tripped it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "hooks"))
import cc_context as hook


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=(), returncode=returncode, stdout=stdout, stderr=stderr)


DUBIOUS_STDERR = (
    "fatal: detected dubious ownership in repository at '/work'\n"
    "To add an exception for this directory, call:\n\n"
    "\tgit config --global --add safe.directory /work\n"
)


@pytest.fixture(autouse=True)
def _reset_trusted_paths():
    """`_trusted_paths` is process-global by design (each hook invocation is
    its own short-lived process); a test process is not, so it must be reset
    between tests or the second test to touch the same path silently skips
    the retry the first test already exercised.
    """
    hook._trusted_paths.clear()
    yield
    hook._trusted_paths.clear()


def test_a_dubious_ownership_failure_is_healed_and_the_call_retried(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ("git", "rev-parse") and len(calls) == 1:
            return _completed(128, stderr=DUBIOUS_STDERR)
        if cmd[:5] == ("git", "config", "--global", "--add", "safe.directory"):
            assert cmd[5] == "/work", "must trust the exact path git named, not the caller's cwd"
            return _completed(0)
        return _completed(0, stdout="/work\n")

    monkeypatch.setattr(hook.subprocess, "run", fake_run)

    result = hook._git("/work", "rev-parse", "--show-toplevel")

    assert result == "/work"
    # The failing call, the config-add, then the retry -- in that order.
    assert calls == [
        ("git", "rev-parse", "--show-toplevel"),
        ("git", "config", "--global", "--add", "safe.directory", "/work"),
        ("git", "rev-parse", "--show-toplevel"),
    ]


def test_a_path_already_tried_this_process_is_not_retried_forever(monkeypatch):
    """One remedy attempt per offending path per process. If the config-add
    genuinely did not fix it (a read-only HOME, say), hammering the same fix
    on every subsequent git call in the session would just be a retry loop
    wearing a disguise.
    """
    config_add_calls = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ("git", "rev-parse"):
            return _completed(128, stderr=DUBIOUS_STDERR)
        if cmd[:5] == ("git", "config", "--global", "--add", "safe.directory"):
            config_add_calls.append(cmd)
            return _completed(0)
        return _completed(0)

    monkeypatch.setattr(hook.subprocess, "run", fake_run)

    first = hook._git("/work", "rev-parse", "--show-toplevel")
    second = hook._git("/work", "rev-parse", "HEAD")

    assert first is None, "the config-add did not actually fix it in this scenario"
    assert second is None
    assert len(config_add_calls) == 1, "must not re-attempt the same fix on every later call"


def test_a_config_add_that_itself_fails_returns_none_without_raising(monkeypatch):
    """A HOME the hook cannot write to (locked-down sandbox, read-only
    filesystem) must degrade to "no repo info for this call", the same as
    any other git failure -- never an exception that could bubble past the
    hook's own always-exit-0 guarantee.
    """

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ("git", "rev-parse"):
            return _completed(128, stderr=DUBIOUS_STDERR)
        if cmd[:5] == ("git", "config", "--global", "--add", "safe.directory"):
            raise OSError("read-only file system")
        return _completed(0)

    monkeypatch.setattr(hook.subprocess, "run", fake_run)

    assert hook._git("/work", "rev-parse", "--show-toplevel") is None


def test_a_git_failure_unrelated_to_ownership_is_not_treated_as_fixable(monkeypatch):
    """Only the specific, git-documented message triggers the remedy -- any
    other failure (not a repo, detached submodule, whatever) must fall
    through to the ordinary "no info" path without touching global git
    config at all.
    """
    config_touched = False

    def fake_run(cmd, **kwargs):
        nonlocal config_touched
        if cmd[:5] == ("git", "config", "--global", "--add", "safe.directory"):
            config_touched = True
            return _completed(0)
        return _completed(128, stderr="fatal: not a git repository\n")

    monkeypatch.setattr(hook.subprocess, "run", fake_run)

    assert hook._git("/not-a-repo", "rev-parse", "--show-toplevel") is None
    assert not config_touched


def test_resolving_a_real_dubious_ownership_repo_recovers_full_repo_info(tmp_path, monkeypatch):
    """End to end against a real git repository: simulate the container
    scenario (files "owned by someone else") by making every call fail once
    with the real error text and then succeed, the way the actual container
    run's self-correction looked in the debug trace this fix was built from.
    """
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "."], cwd=work, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=work, check=True)
    (work / "f.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=work, check=True)

    monkeypatch.setattr(hook, "REPO_CACHE_PATH", tmp_path / "repo-cache.json")
    monkeypatch.setattr(hook, "LOCKS_DIR", tmp_path / "locks")
    # Sandboxes the real `git config --global --add` this test intentionally
    # exercises to a throwaway file, rather than writing a safe.directory
    # entry into whoever runs this test suite's real ~/.gitconfig.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))

    real_run = subprocess.run
    # Only the very first git call fails -- matching what the real container
    # trace this test is built from actually showed: once the safe.directory
    # exception is written, it is written for the repository, not for one
    # command, so every later call (the retry included) succeeds for real.
    failed_already = False

    def flaky_run(cmd, **kwargs):
        nonlocal failed_already
        if not failed_already and cmd[0] == "git" and cmd[1] != "config":
            failed_already = True
            return _completed(128, stderr=DUBIOUS_STDERR.replace("/work", str(work)))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(hook.subprocess, "run", flaky_run)

    result = hook.resolve_repo(str(work))

    assert result is not None
    assert result["head_sha"]
    assert result["branch"] in ("main", "master")
    assert result["worktree_root"] == str(work)
