"""cc_context.py's per-repo git lock: concurrent hook processes must not race
git into missing a record.

Found against a real vendor, not written speculatively: Kimi CLI's hook
engine dispatches every hook for one event concurrently (`asyncio.gather`,
unlike the sequential dispatch every other supported agent uses), so several
`cc_context.py` processes routinely call `git` against the same worktree at
the same instant. Under a loaded machine, enough concurrent `git`
subprocesses against one repo was occasionally enough contention on its own
to blow the per-call `GIT_TIMEOUT_S` budget, resolving nothing for that call
and dropping the `SessionInterval` with no error anywhere
(`test_kimi_cli_container.py`'s "no interval recorded" flake). `resolve_repo`
now serialises its git-heavy section per repository with an advisory file
lock; these tests pin that it actually removes the race, that a stuck lock
degrades to running unlocked rather than hanging or dropping the record, and
that the lock file itself lives under the state dir like every other bit of
this hook's on-disk state.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "hooks"))
import cc_context as hook


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hook, "LOCKS_DIR", tmp_path / "state" / "locks")
    monkeypatch.setattr(hook, "REPO_CACHE_PATH", tmp_path / "state" / "repo-cache.json")

    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", ".")
    git(work, "config", "user.email", "t@t.t")
    git(work, "config", "user.name", "T")
    git(work, "remote", "add", "origin", "https://github.com/tokenomics/lock-test.git")
    (work / "README.md").write_text("x\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "init")
    return work


def test_n_concurrent_hook_processes_against_one_repo_all_resolve_it(repo):
    """The race this fix exists to close: before the lock, a burst of
    concurrent `git` calls against one worktree could occasionally starve
    each other past `GIT_TIMEOUT_S` and resolve nothing. Serialised, every
    caller should still get a complete repo dict -- none silently blank.
    """
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: hook.resolve_repo(str(repo)), range(16)))

    assert all(result is not None for result in results)
    assert all(result["repo_slug"] == "github.com/tokenomics/lock-test" for result in results)
    assert all(result["head_sha"] for result in results)
    assert all((result["branch"] or "") in ("main", "master") for result in results)


def test_concurrent_resolution_writes_the_repo_cache_exactly_once_worth_of_data(repo):
    """A torn or repeatedly-rewritten cache would still resolve correctly per
    call (every field is re-derivable), but the lock's whole point is that the
    cache-miss branch -- the two extra git calls -- runs once, not sixteen
    times racing to write the same file.
    """
    calls = []
    real_git = hook._git

    def counting_git(cwd, *args):
        if args[:2] == ("remote", "get-url"):
            calls.append(args)
        return real_git(cwd, *args)

    import cc_context

    orig = cc_context._git
    cc_context._git = counting_git
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(lambda _: hook.resolve_repo(str(repo)), range(16)))
    finally:
        cc_context._git = orig

    # Serialised access to the cache-miss branch means only the first caller
    # through the lock ever needs to ask git for the remote -- every later
    # caller finds the cache already populated. Not a strict "exactly one":
    # a thread can still lose the race to observe `cached is None` right as
    # another thread is mid-write, so allow a small margin rather than assert
    # a brittle exact count.
    assert len(calls) <= 4, f"cache-miss git calls should be rare under a shared lock: {calls}"


def test_a_lock_held_by_someone_else_falls_through_to_running_unlocked(repo, monkeypatch):
    """A wedged lock holder -- a crashed process that never released it, or
    one legitimately still inside its own git calls -- must not turn this
    into a hang or a dropped record. Past the bounded wait, resolution
    proceeds without the lock rather than giving up.
    """
    monkeypatch.setattr(hook, "GIT_LOCK_WAIT_S", 0.2)

    root = hook._git(str(repo), "rev-parse", "--show-toplevel")
    import fcntl

    hook.LOCKS_DIR.mkdir(parents=True, exist_ok=True)
    import hashlib

    digest = hashlib.sha256(root.encode()).hexdigest()[:16]
    lock_path = hook.LOCKS_DIR / f"{digest}.lock"
    holder = open(lock_path, "a+")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        result = hook.resolve_repo(str(repo))
        elapsed = time.monotonic() - started

        assert result is not None, "a contended lock must not drop the record"
        assert result["head_sha"], "resolution must still run, just unlocked"
        # Bounded by the wait plus the (fast, local) git calls themselves --
        # nowhere near the old GIT_TIMEOUT_S=3s per call, let alone a hang.
        assert elapsed < 2.0, f"fell through too slowly: {elapsed}s"
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_a_held_lock_never_makes_the_hook_exit_non_zero(repo, monkeypatch, capsys):
    """Invariant #10: a telemetry hook must never fail a tool call. Even with
    the repo's lock held by another process for the hook's entire run,
    `main()` still returns 0 and still emits a record.
    """
    monkeypatch.setattr(hook, "GIT_LOCK_WAIT_S", 0.1)
    monkeypatch.setattr(hook, "SPOOL_PATH", hook.STATE_DIR / "spool.jsonl")
    monkeypatch.setattr(hook, "SESSION_STATE_PATH", hook.STATE_DIR / "session-state.json")
    monkeypatch.setattr(hook, "spawn_uploader", lambda: None)

    root = hook._git(str(repo), "rev-parse", "--show-toplevel")
    import fcntl
    import hashlib

    hook.LOCKS_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(root.encode()).hexdigest()[:16]
    holder = open(hook.LOCKS_DIR / f"{digest}.lock", "a+")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    try:
        payload = {
            "session_id": "s1",
            "hook_event_name": "SessionStart",
            "cwd": str(repo),
        }
        monkeypatch.setattr(sys, "argv", ["cc_context.py"])
        monkeypatch.setattr(sys.stdin, "read", lambda: __import__("json").dumps(payload))

        exit_code = hook.main()
        assert exit_code == 0

        spooled = [
            __import__("json").loads(line)
            for line in hook.SPOOL_PATH.read_text().splitlines()
            if line
        ]
        assert len(spooled) == 1
        assert spooled[0]["event"] == "SessionStart"
        assert spooled[0]["head_sha"]
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_the_lock_file_lives_under_the_state_dir(repo):
    hook.resolve_repo(str(repo))
    lock_files = list(hook.LOCKS_DIR.glob("*.lock"))
    assert len(lock_files) == 1
    assert lock_files[0].parent == hook.STATE_DIR / "locks"


def test_two_threads_serialise_rather_than_run_the_locked_section_concurrently(repo):
    """Direct proof of mutual exclusion, independent of git's own behaviour:
    two callers of `_repo_git_lock` for the same root must never both be
    inside the `with` block at once.
    """
    root = hook._git(str(repo), "rev-parse", "--show-toplevel")
    inside = threading.Event()
    overlap = threading.Event()
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        with hook._repo_git_lock(root):
            if inside.is_set():
                overlap.set()
            inside.set()
            time.sleep(0.1)
            inside.clear()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not overlap.is_set(), "two threads held the same repo's lock at once"
