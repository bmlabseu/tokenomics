#!/usr/bin/env python3
"""Agent session-context hook.

Agent telemetry is keyed by a session id but carries no git context. This
resolves repo/branch/HEAD and ships it under the same session id so the backend
can join the two.

Runs under Claude Code, Codex and Copilot CLI unchanged -- all three speak the
same hook protocol, down to the field names (Codex's implementation is called
`ClaudeHooksEngine`). Cursor and OpenCode reach it through the adapters in
`agent/adapters/`, which is why nothing below reads a vendor-specific field.

Never blocks, never breaks a session: bounded git calls, local spool, detached
upload, always exits 0.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCHEMA_VERSION = 1

# Bounded so a wedged git (network remote, NFS mount) cannot stall a tool call.
# Raised from 2.0: kimi-cli's hook engine runs every hook for one event in
# parallel (asyncio.gather, not the sequential dispatch every other agent
# here uses), which can burst several `git` subprocesses at once under a
# loaded machine -- observed, in a real container test, occasionally missing
# the old 2s budget and resolving no repo at all for that call. Kept below
# the shortest PreToolUse hook timeout in this repo's own generators
# (kimi-cli's own snapshot phase: 4s) so a slow git call still has this
# process return in time to report a partial result, rather than being
# killed outright by the caller's own timeout with nothing reported at all.
GIT_TIMEOUT_S = 3.0
UPLOAD_TIMEOUT_S = 5.0
SPOOL_MAX_BYTES = 8 * 1024 * 1024
BATCH_SIZE = 500

STATE_DIR = Path(os.environ.get("TOKENOMICS_STATE_DIR") or Path.home() / ".claude" / "tokenomics")
SNAPSHOT_PATH = STATE_DIR / "line-snapshot.json"
SPOOL_PATH = STATE_DIR / "spool.jsonl"
REPO_CACHE_PATH = STATE_DIR / "repo-cache.json"
SESSION_STATE_PATH = STATE_DIR / "session-state.json"
REPO_POLICY_PATH = STATE_DIR / "repo-policy.json"
LOCKS_DIR = STATE_DIR / "locks"

# Bounded so a wedged lock holder -- another hook process itself stuck on a
# slow git call, or a stale lock nobody released -- cannot make this process
# wait longer than it would have taken to just run unlocked. Serialising git
# resolution turns concurrent contention into a queue; this bound is what
# stops the queue itself from becoming a new way to miss a record.
GIT_LOCK_WAIT_S = 5.0
_LOCK_POLL_S = 0.05

# The marker that stands in for a repository the organisation does not collect.
# Must stay byte-identical to attribution.buckets.UNSCOPED; the hook cannot
# import it, being standalone and stdlib-only, so a backend test reads this
# constant out of this file and asserts the two agree.
UNSCOPED = "__unscoped__"

# Always emitted: these define interval boundaries.
ALWAYS_EMIT = {"SessionStart", "SessionEnd", "CwdChanged"}

# Line attribution needs a before/after pair around the agent's writes, but no
# two vendors name that pair the same way, and Cursor has no before-edit hook at
# all -- its pair is turn-shaped (beforeSubmitPrompt/stop) rather than
# tool-shaped. So the generated config states the role outright with --phase and
# the vendor's own event name stays a label. Claude Code configs written before
# this existed carry no --phase, hence the fallback.
PHASE_BY_EVENT = {"PreToolUse": "snapshot", "PostToolUse": "settle"}

# Gemini CLI names its tool hooks BeforeTool/AfterTool rather than
# PreToolUse/PostToolUse -- everything else about its payload (session_id,
# cwd, hook_event_name, tool_name, tool_input) already matches our own field
# names verbatim, confirmed by dumping a real hook invocation's stdin. Aliased
# here rather than adding a second event-name vocabulary throughout
# build_record, since --phase already carries the snapshot/settle decision
# explicitly and the only other reader of the literal name is the
# PostToolUse/PostToolUseFailure check below.
GEMINI_CLI_EVENT_ALIASES = {"BeforeTool": "PreToolUse", "AfterTool": "PostToolUse"}

# Qwen Code (a Gemini CLI fork) names its tool hooks PreToolUse/PostToolUse
# already -- no alias needed there -- but its session-boundary events are
# documented as dotted lowercase (session.start/session.end) rather than
# Claude's SessionStart/SessionEnd, which ALWAYS_EMIT checks for verbatim.
# Not verified against the real binary (see otlp/dialects/qwen_code.py's
# module docstring on why); if the real payload turns out to already say
# "SessionStart"/"SessionEnd", this alias is a harmless no-op.
QWEN_CODE_EVENT_ALIASES = {"session.start": "SessionStart", "session.end": "SessionEnd"}


# --------------------------------------------------------------------------
# git resolution
# --------------------------------------------------------------------------

# Found empirically while chasing the Kimi CLI container test's "no interval
# recorded" flake down to its actual cause -- it was never GIT_TIMEOUT_S or
# the concurrent-dispatch race the lock above narrows. A per-repo debug trace
# (git call, args, timing, result) showed the *first* couple of git calls in
# a fresh session failing instantly (not timing out) with exit 128 and
# "detected dubious ownership", and every later call in the same run
# succeeding -- something else (kimi-cli's own git usage, in that case)
# happened to fix it moments later. Any worktree whose files are owned by a
# different uid than the one running this hook trips this check: a bind
# mount in a container or dev container, a repo cloned by root and run as a
# normal user, some CI runners. Unhandled, it fails identically for *every*
# git call in the session, not occasionally -- so instead of a partial miss
# you get a session with no branch/head at all. Git's own error message names
# the exact remedy and the exact path; this applies it once per offending
# path per process and retries the one call that tripped it, which is
# following the fix the message is already telling us to make, not adding a
# blind retry loop.
_DUBIOUS_OWNERSHIP = re.compile(r"detected dubious ownership in repository at '(.+)'")
_trusted_paths: set[str] = set()


def _trust_and_retry(cwd: str, args: tuple[str, ...], stderr: str):
    match = _DUBIOUS_OWNERSHIP.search(stderr or "")
    if not match:
        return None
    path = match.group(1)
    if path in _trusted_paths:
        # Already tried for this path in this process; whatever is still
        # wrong is not this, so do not retry-loop on the same fix forever.
        return None
    _trusted_paths.add(path)
    try:
        config = subprocess.run(
            ("git", "config", "--global", "--add", "safe.directory", path),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if config.returncode != 0:
        return None
    return _run_git(cwd, args)


def _run_git(cwd: str, args: tuple[str, ...]):
    try:
        return subprocess.run(
            ("git", *args),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            # A dirty stdin/stderr from the user's shell profile is not our
            # problem, but an inherited terminal prompt would be, so make git
            # strictly non-interactive.
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git(cwd: str, *args: str) -> str | None:
    out = _run_git(cwd, args)
    if out is not None and out.returncode != 0:
        retried = _trust_and_retry(cwd, args, out.stderr)
        if retried is not None:
            out = retried
    if out is None or out.returncode != 0:
        return None
    value = out.stdout.strip()
    return value or None


# The scheme is removed before matching rather than made optional inside the
# pattern. As one optional group it could be skipped on backtracking, so
# "https://github.com/" matched with host="https" and path="//github.com" and
# produced the plausible-looking key "https/github.com" for a URL naming no
# repository at all. Stripping it first makes that unrepresentable.
_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)
_REMOTE = re.compile(
    r"^(?:[^/@]+@)?(?P<host>[^/:]+)(?::\d+)?[:/](?P<path>.+?)(?:\.git)?/?$",
    re.I,
)


def normalize_remote(url: str) -> str | None:
    """Reduce any remote URL to `host/path`.

    Must stay byte-identical to normalize_repo_key in backend/vcs -- they never
    talk to each other, and a mismatch silently breaks every repo join.
    """
    url = url.strip()
    match = _REMOTE.match(_SCHEME.sub("", url))
    if not match:
        return None
    host = match.group("host").lower()
    # Case-folded whole, not just the host.
    #
    # GitHub and GitLab both treat repository paths case-insensitively, and the
    # two sources we join disagree about casing: `gh repo clone acme/billing`
    # writes the remote as typed, while a webhook reports the canonical
    # `Acme/Billing`. Folding only the host left those as two different keys for
    # one repository, so the session never joined and nothing errored.
    #
    # The cost is a self-hosted server with genuinely case-distinct paths, where
    # two repositories would collapse into one key. No such host is supported,
    # and a join that silently never happens is the worse failure.
    path = match.group("path").strip("/").lower()
    if not host or not path:
        return None
    return f"{host}/{path}"


# Files changed by one commit, with line counts. Bounded because a vendored
# dependency bump or a generated lockfile can touch thousands of files and this
# runs inside a hook that must never delay a tool call.
MAX_COMMIT_FILES = 200


def commit_stats(cwd: str, sha: str) -> list[dict] | None:
    """`git show --numstat` for one commit, as [{path, added, removed}].

    Line counts, because a percentage of *files* answers a different question
    from a percentage of *code*, and a reader will assume the second.

    Binary files report `-` for both counts rather than a number; they are
    skipped rather than counted as zero, since a changed binary is not zero
    lines of anything.
    """
    out = _git(cwd, "show", "--numstat", "--format=", "--no-renames", sha)
    if out is None:
        return None

    files = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, removed, path = parts
        if added == "-" or removed == "-":
            continue
        try:
            files.append({"path": path, "added": int(added), "removed": int(removed)})
        except ValueError:
            continue
        if len(files) >= MAX_COMMIT_FILES:
            break
    return files


# --------------------------------------------------------------------------
# line attribution (opt-in)
# --------------------------------------------------------------------------
#
# Which lines an agent changed, without ever reading what is on them.
#
# `git diff --unified=0` prints hunk headers -- `@@ -12,3 +12,5 @@` -- naming
# the line numbers that differ from HEAD. Taking that before a tool runs and
# again after it isolates exactly the lines that tool changed, because nothing
# else edited the file in between. Line numbers are not source: the payload can
# say "the agent changed lines 40-44 of that file" and still carry no code.
#
# Off unless TOKENOMICS_LINE_ATTRIBUTION=1. It is a finer-grained observation of a
# person's work than anything else here, so it is a decision an organisation
# makes deliberately rather than a default it discovers later.

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
MAX_RANGES_PER_FILE = 400
# Snapshots are written on every edit, so the file must stay small.
MAX_SNAPSHOT_FILES = 50


def line_attribution_enabled() -> bool:
    return os.environ.get("TOKENOMICS_LINE_ATTRIBUTION") == "1"


# Kept to the set the fact table already knows (backend/otlp/enrich.py). An
# unrecognised name would still file the session under a tool no query
# groups by, which is what this set guards against.
KNOWN_AGENTS = {
    "claude_code",
    "codex",
    "copilot",
    "cursor",
    "opencode",
    "gemini_cli",
    "qwen_code",
    "dsh",
    "reasonix",
    "goose",
    "kimi_cli",
}


def agent_name() -> str:
    """Which CLI is running this hook.

    Stated by the generated config rather than sniffed: Codex and Copilot CLI
    send byte-identical payloads to Claude Code's, so there is nothing in the
    payload left to tell them apart.
    """
    name = (_arg("--agent") or os.environ.get("TOKENOMICS_AGENT") or "claude_code").strip()
    return name if name in KNOWN_AGENTS else "claude_code"


def _arg(flag: str) -> str | None:
    try:
        return sys.argv[sys.argv.index(flag) + 1]
    except (ValueError, IndexError):
        return None


def changed_lines(cwd: str, path: str, *, against: str | None = None) -> list[list[int]]:
    """Line ranges in `path` that differ, as [[start, end], ...].

    `against` names a commit to compare with; omitted compares the working copy
    to HEAD. Only the new-side line numbers are taken -- a deletion reports the
    line it was removed at, which is the line a reader would point to.
    """
    args = ["diff", "--unified=0", "--no-color", "--no-ext-diff"]
    if against:
        args = ["show", "--unified=0", "--no-color", "--format=", against, "--"]
    else:
        args += ["--", path]
    out = _git(cwd, *args) if against is None else _git(cwd, *args, path)
    if out is None:
        return []

    ranges: list[list[int]] = []
    for line in out.splitlines():
        match = HUNK.match(line)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2) or 1)
        if count == 0:
            # A pure deletion: zero new lines, but the position still matters.
            ranges.append([start, start])
        else:
            ranges.append([start, start + count - 1])
        if len(ranges) >= MAX_RANGES_PER_FILE:
            break
    return ranges


DIFF_TARGET = re.compile(r"^\+\+\+ (?:b/)?(.*)$")


def worktree_lines(cwd: str) -> dict[str, list[list[int]]]:
    """Every line in the worktree that differs from HEAD, keyed by path.

    Deliberately asks git rather than the tool payload. Only Claude Code names
    the file it is about to edit; Codex hands the hook an opaque `apply_patch`
    envelope, OpenCode passes tool-specific args, and an edit made with `sed` in
    a Bash call names nothing at all. Asking git what actually changed is the
    one method that works identically for every agent -- and it catches the
    shell-edit case, which no amount of payload parsing ever could.
    """
    out = _git(cwd, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-renames")
    if out is None:
        return {}

    result: dict[str, list[list[int]]] = {}
    ranges: list[list[int]] | None = None
    for line in out.splitlines():
        target = DIFF_TARGET.match(line)
        if target:
            path = target.group(1)
            # A deletion writes `+++ /dev/null`. There is no new-side line to
            # attribute, and leaving the previous file selected would file the
            # next hunk against the wrong path.
            if path == "/dev/null" or len(result) >= MAX_SNAPSHOT_FILES:
                ranges = None
            else:
                ranges = result.setdefault(path, [])
            continue
        if ranges is None or len(ranges) >= MAX_RANGES_PER_FILE:
            continue
        match = HUNK.match(line)
        if match:
            start = int(match.group(1))
            count = int(match.group(2) or 1)
            ranges.append([start, start] if count == 0 else [start, start + count - 1])
    return result


def untracked_files(cwd: str) -> set[str]:
    """Paths git does not track yet.

    A file the agent creates is invisible to `git diff`, so without this every
    brand-new file counts as human-written -- and for a greenfield change that
    is most of the diff. Only the set of names is taken here; see
    `_new_file_lines` for why existence is all we are allowed to use.
    """
    out = _git(cwd, "ls-files", "--others", "--exclude-standard")
    if not out:
        return set()
    return set(out.splitlines()[:MAX_SNAPSHOT_FILES])


def _new_file_lines(cwd: str, path: str) -> list[list[int]]:
    """The whole of a file that did not exist before the agent ran.

    Claimed in full only because it did not exist at snapshot time, so there is
    no earlier human work in it to steal. A file that was already there and
    already untracked is skipped entirely rather than guessed at -- the same
    rule the tracked path follows when its snapshot is missing.
    """
    try:
        with open(os.path.join(cwd, path), "rb") as handle:
            count = sum(1 for _ in handle)
    except OSError:
        return []
    return [[1, count]] if count else []


def _as_set(ranges: list[list[int]]) -> set:
    out = set()
    for start, end in ranges:
        out.update(range(start, end + 1))
    return out


def _to_ranges(lines: set) -> list[list[int]]:
    """Collapse line numbers back into ranges, so the payload stays small."""
    out: list[list[int]] = []
    for line in sorted(lines):
        if out and line == out[-1][1] + 1:
            out[-1][1] = line
        else:
            out.append([line, line])
    return out


def agent_lines(before: list[list[int]], after: list[list[int]]) -> list[list[int]]:
    """Lines that began differing from HEAD while the tool ran.

    Nothing else touched the file between the two snapshots, so the difference
    is the agent's edit and nobody else's.
    """
    return _to_ranges(_as_set(after) - _as_set(before))


@contextlib.contextmanager
def _repo_git_lock(root: str):
    """Serialises the git-resolution section below for one repository.

    Found against a real vendor, not written speculatively: Kimi CLI's hook
    engine dispatches every hook for one event concurrently (`asyncio.gather`,
    not the sequential dispatch every other supported agent uses), so several
    `cc_context.py` processes can call `git` against the same worktree at the
    same instant. Enough concurrent `git` subprocesses against one repo --
    contending on the index, packed-refs, the object store -- was, under
    load, occasionally enough on its own to blow the per-call GIT_TIMEOUT_S
    budget and resolve nothing for that call, which meant a dropped
    SessionInterval with no error anywhere. Locking here turns "N processes
    racing and some losing" into "N processes queueing" for the calls that
    matter: the remote/root-commit lookup on a cache miss, and the
    always-run branch/head lookups.

    Advisory and best-effort: any failure to create or acquire the lock --
    including a platform with no `fcntl` -- falls through to running
    unlocked rather than dropping the record. A lock that can fail closed
    would be a new way for this hook to break a session, which is worse than
    the race it exists to narrow.
    """
    try:
        import fcntl
    except ImportError:
        yield False
        return

    try:
        LOCKS_DIR.mkdir(parents=True, exist_ok=True)
        # Keyed on the repo root, not the caller's cwd, so a monorepo checked
        # out once and driven from several subdirectories still serialises
        # against itself instead of taking out one lock per subdirectory.
        digest = hashlib.sha256(root.encode()).hexdigest()[:16]
        handle = open(LOCKS_DIR / f"{digest}.lock", "a+")
    except OSError:
        yield False
        return

    acquired = False
    deadline = time.monotonic() + GIT_LOCK_WAIT_S
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(_LOCK_POLL_S)
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            handle.close()


def resolve_repo(cwd: str) -> dict | None:
    root = _git(cwd, "rev-parse", "--show-toplevel")
    if not root:
        return None

    with _repo_git_lock(root):
        cache = _read_json(REPO_CACHE_PATH, default={})
        cached = cache.get(root)
        if cached is None:
            remote_url = _git(cwd, "remote", "get-url", "origin")
            slug = normalize_remote(remote_url) if remote_url else None
            # Remoteless repos still need stable identity; the root commit is
            # identical across every clone.
            root_commit = _git(cwd, "rev-list", "--max-parents=0", "--max-count=1", "HEAD")
            cached = {
                "repo_slug": slug,
                "root_commit": root_commit,
                "repo_name": Path(root).name,
            }
            cache[root] = cached
            _write_json(REPO_CACHE_PATH, cache)

        branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        head_sha = _git(cwd, "rev-parse", "HEAD")

    return {
        "repo_slug": cached.get("repo_slug"),
        "repo_root_commit": cached.get("root_commit"),
        "repo_name": cached.get("repo_name"),
        # "HEAD" means detached; null so the backend falls back to sha matching.
        "branch": None if branch == "HEAD" else branch,
        "head_sha": head_sha,
        "worktree_root": root,
    }


# --------------------------------------------------------------------------
# repository scope
# --------------------------------------------------------------------------
#
# Whether this repository is one the organisation collects at all.
#
# People use one machine for company work and their own projects, and the
# ingest key does not stop at the office door. Deciding here means a side
# project's name, branch and file paths never leave the laptop -- which is a
# better answer to "what do you collect about me" than any amount of
# server-side deletion, and it is the honest one to give a works council.
#
# Two things this deliberately is not.
#
# It is not the control. The server re-derives the same verdict for every
# record that names a repository, because this file sits on a machine its
# owner can edit and its policy cache can be an hour stale. What happens here
# is that the data is not sent; what happens there is that it is not stored.
#
# It is not a drop. An out-of-scope repository still emits a record, stripped
# to the session id and the timestamp, because the backend's interval timeline
# is a step function: say nothing and the previous repository's interval runs
# on through the gap, and a side project's cost is billed to whichever company
# pull request the developer had open before they switched. `should_emit`
# collapses the stripped records to roughly one per scope change, so a session
# spent entirely outside scope sends three records rather than one per tool
# call.


def _bool_env(name: str) -> bool | None:
    value = os.environ.get(name)
    if value is None or value == "":
        return None
    return value.strip().lower() in ("1", "true", "yes", "on")


def repo_policy() -> dict | None:
    """What this machine believes the organisation collects.

    The cached copy wins over the deployed one. Both are set by the same
    organisation, but the cache is the live answer and the one the server will
    actually enforce, so preferring it keeps the two ends agreeing instead of
    redacting records the server would have accepted.

    None means nobody has said anything -- neither MDM nor a backend this
    machine has ever reached. Then everything is in scope: a laptop that
    cannot ask must not quietly stop measuring, and the server is still there
    to refuse what it does not want.
    """
    cached = _read_json(REPO_POLICY_PATH, default=None)
    if isinstance(cached, dict) and cached:
        return cached

    allow = [
        pattern.strip().lower()
        for pattern in (os.environ.get("TOKENOMICS_REPO_ALLOW") or "").split(",")
        if pattern.strip()
    ]
    local = _bool_env("TOKENOMICS_COLLECT_LOCAL_REPOS")
    unknown = _bool_env("TOKENOMICS_COLLECT_UNKNOWN_REPOS")
    if not allow and local is None and unknown is None:
        return None

    return {
        "collect_local_repos": bool(local),
        "collect_unknown_repos": bool(unknown),
        "repo_owners": [],
        "repo_allow": allow,
    }


def repo_in_scope(repo: dict) -> bool:
    """Mirrors vcs.scoping.RepoScope.allows. The two must agree."""
    policy = repo_policy()
    if policy is None:
        return True

    slug = repo.get("repo_slug")
    if not slug:
        # No remote. Decidable with no knowledge of the organisation at all,
        # which is why this branch needs no equivalent of the guard below.
        return bool(policy.get("collect_local_repos"))

    owners = [owner.lower() for owner in policy.get("repo_owners") or []]
    patterns = [pattern.lower() for pattern in policy.get("repo_allow") or []]
    if policy.get("collect_unknown_repos") or not (owners or patterns):
        # Before anyone has said which remotes are the organisation's, every
        # remote is equally unknown, and filtering on that would stop
        # measuring the company's own repositories on day one.
        return True

    slug = slug.lower()
    parts = slug.split("/")
    if len(parts) >= 2 and "/".join(parts[:2]) in owners:
        return True
    return any(fnmatch.fnmatchcase(slug, pattern) for pattern in patterns)


# --------------------------------------------------------------------------
# payload construction
# --------------------------------------------------------------------------


def _hash_path(rel_path: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{rel_path}".encode()).hexdigest()[:16]


def extract_paths(payload: dict, worktree_root: str | None, *, raw: bool = False) -> list[str]:
    """Edited paths relative to the repo root. Anything outside is dropped.

    `raw` skips path hashing. Only the line-attribution snapshot uses it, and
    only in memory: git needs a real path to diff, and the hashed form is what
    leaves the machine. A hashed path would silently diff nothing and report
    every edit as unattributed.
    """
    tool_input = payload.get("tool_input") or {}
    candidates = []
    for key in ("file_path", "notebook_path", "path"):
        value = tool_input.get(key)
        if isinstance(value, str):
            candidates.append(value)
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict) and isinstance(edit.get("file_path"), str):
            candidates.append(edit["file_path"])

    if not worktree_root:
        return []

    salt = os.environ.get("TOKENOMICS_PATH_SALT", "")
    hash_paths = os.environ.get("TOKENOMICS_HASH_PATHS") == "1"

    out = []
    # Not `raw`: that is this function's own parameter, and rebinding it here
    # made every path truthy, so the hashed branch below was unreachable and
    # TOKENOMICS_HASH_PATHS silently uploaded plaintext paths.
    for candidate in candidates:
        try:
            rel = os.path.relpath(os.path.realpath(candidate), os.path.realpath(worktree_root))
        except (OSError, ValueError):
            continue
        if rel.startswith(".."):
            continue
        out.append(rel if raw else (_hash_path(rel, salt) if hash_paths else rel))
    return sorted(set(out))


def normalize_payload(payload: dict) -> dict:
    """Fill the fields this hook reads from whatever the vendor called them.

    Claude Code, Codex and Copilot CLI need nothing here -- they already send
    `session_id`/`cwd`. Cursor sends the same hook events with the same
    `tool_name`/`tool_input` but names the session `conversation_id` and gives
    the working directory as a list of workspace roots. Reasonix's native hook
    payload renames three more fields the same way -- `sessionId`, `event`,
    `toolName` -- but is otherwise shaped like everything else here. That is
    the whole of the difference in every case, so it is a rename rather than
    an adapter. Gemini CLI needs no field rename at all -- only its tool-hook
    event *names* differ (see GEMINI_CLI_EVENT_ALIASES). Goose (following the
    Open Plugins hooks spec, confirmed against its own hooks.md and a real
    hook invocation in test_goose_container.py) matches this vocabulary too,
    down to the event names, except it calls the working directory
    `working_dir` rather than `cwd`.
    """
    if not payload.get("session_id"):
        conversation = payload.get("conversation_id") or payload.get("sessionId")
        if conversation:
            payload["session_id"] = conversation
    if not payload.get("cwd"):
        roots = payload.get("workspace_roots")
        if isinstance(roots, list) and roots and isinstance(roots[0], str):
            payload["cwd"] = roots[0]
        elif isinstance(payload.get("working_dir"), str):
            payload["cwd"] = payload["working_dir"]
    if not payload.get("hook_event_name"):
        event = payload.get("event")
        if event:
            payload["hook_event_name"] = event
    event_name = payload.get("hook_event_name")
    if event_name in GEMINI_CLI_EVENT_ALIASES:
        payload["hook_event_name"] = GEMINI_CLI_EVENT_ALIASES[event_name]
    elif event_name in QWEN_CODE_EVENT_ALIASES:
        payload["hook_event_name"] = QWEN_CODE_EVENT_ALIASES[event_name]
    if not payload.get("tool_name"):
        tool_name = payload.get("toolName")
        if tool_name:
            payload["tool_name"] = tool_name
    return payload


def build_record(payload: dict, *, phase: str | None = None) -> dict | None:
    payload = normalize_payload(payload)
    session_id = payload.get("session_id")
    if not session_id:
        return None

    cwd = payload.get("cwd") or os.getcwd()
    event = payload.get("hook_event_name") or "unknown"
    phase = phase or PHASE_BY_EVENT.get(event)
    repo = resolve_repo(cwd) or {}

    if repo and not repo_in_scope(repo):
        # Everything that would say where this is stays on the machine. What
        # is left is the session id, when it happened, and which CLI -- all of
        # which the cost telemetry already carries, so this discloses nothing
        # the backend does not have. A snapshot phase is bookkeeping and never
        # uploads anyway, so it is dropped rather than stripped.
        if phase == "snapshot":
            return None
        return {
            "schema_version": SCHEMA_VERSION,
            "session_id": session_id,
            "event": event,
            "ts": time.time(),
            "tool": agent_name(),
            "repo_scope": "unscoped",
        }

    record = {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "event": event,
        "ts": time.time(),
        "repo_slug": repo.get("repo_slug"),
        "repo_root_commit": repo.get("repo_root_commit"),
        "repo_name": repo.get("repo_name"),
        "branch": repo.get("branch"),
        "head_sha": repo.get("head_sha"),
        "agent_id": payload.get("agent_id"),
        "permission_mode": payload.get("permission_mode"),
        # Which CLI produced this. Without it every agent's sessions land in one
        # namespace, and a team running two of them cannot be told that one
        # wrote the lines and the other did not.
        "tool": agent_name(),
    }

    if event in ("PostToolUse", "PostToolUseFailure"):
        record["tool_name"] = payload.get("tool_name")
        paths = extract_paths(payload, repo.get("worktree_root"))
        if paths:
            record["paths"] = paths

    worktree = repo.get("worktree_root")

    # Which lines the agent just changed. Taken as the difference between two
    # snapshots around the agent's writes, so it is this agent's work and nobody
    # else's -- and it is line numbers, never content.
    if phase == "snapshot" and worktree and line_attribution_enabled():
        _snapshot(session_id, worktree)
        # A snapshot is bookkeeping, not an observation worth uploading.
        return None

    if phase == "settle" and worktree and line_attribution_enabled():
        edits = _agent_edits(session_id, worktree)
        if edits:
            record["edits"] = edits

    # Line counts for a commit we have not reported before. Sent from here
    # rather than fetched from the provider later: the working copy already has
    # them, so this costs one cheap git call instead of one API request per
    # commit, and it works for a repository we have no VCS connection to.
    head = repo.get("head_sha")
    if head and worktree and head != _last_head(session_id):
        stats = commit_stats(worktree, head)
        if stats:
            if line_attribution_enabled():
                for entry in stats:
                    entry["lines"] = changed_lines(worktree, entry["path"], against=head)
            record["commit_files"] = stats

    return record


def _snapshot(session_id: str, worktree: str) -> None:
    """Record how the whole worktree differs from HEAD before the agent writes."""
    state = _read_json(SNAPSHOT_PATH, default={})
    state[session_id] = {
        "diff": worktree_lines(worktree),
        "untracked": sorted(untracked_files(worktree)),
    }
    _write_json(SNAPSHOT_PATH, state)


def _agent_edits(session_id: str, worktree: str) -> list[dict]:
    """Lines that started differing from HEAD while the agent ran."""
    state = _read_json(SNAPSHOT_PATH, default={})
    bucket = state.get(session_id)
    # No snapshot means the pair was broken -- a snapshot phase that never fired,
    # or a config carrying only the settle half. Claiming the difference now
    # would hand the agent every uncommitted line the developer had already
    # written, so claim nothing.
    if not isinstance(bucket, dict) or "diff" not in bucket:
        return []

    before = bucket.get("diff") or {}
    before_untracked = set(bucket.get("untracked") or [])
    after = worktree_lines(worktree)

    salt = os.environ.get("TOKENOMICS_PATH_SALT", "")
    hash_paths = os.environ.get("TOKENOMICS_HASH_PATHS") == "1"

    edits = []
    for path, now in sorted(after.items()):
        lines = agent_lines(before.get(path, []), now)
        if lines:
            edits.append({"path": _hash_path(path, salt) if hash_paths else path, "lines": lines})

    for path in sorted(untracked_files(worktree) - before_untracked):
        lines = _new_file_lines(worktree, path)
        if lines:
            edits.append({"path": _hash_path(path, salt) if hash_paths else path, "lines": lines})

    state.pop(session_id, None)
    _write_json(SNAPSHOT_PATH, state)
    return edits[:MAX_SNAPSHOT_FILES]


def _last_head(session_id: str) -> str | None:
    state = _read_json(SESSION_STATE_PATH, default={})
    entry = state.get(session_id)
    return entry[1] if isinstance(entry, list) and len(entry) > 1 else None


def should_emit(record: dict) -> bool:
    """Suppress records carrying no new information."""
    state = _read_json(SESSION_STATE_PATH, default={})
    key = record["session_id"]
    current = [record.get("branch"), record.get("head_sha")]

    forced = record["event"] in ALWAYS_EMIT or bool(record.get("paths"))
    if not forced and state.get(key) == current:
        return False

    # Written on every emit including forced ones, or the next plain
    # PostToolUse has nothing to compare against and always slips through.
    state[key] = current
    if len(state) > 200:
        state = dict(list(state.items())[-100:])
    _write_json(SESSION_STATE_PATH, state)
    return True


# --------------------------------------------------------------------------
# spool + upload
# --------------------------------------------------------------------------


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write_json(path: Path, value) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(value))
        tmp.replace(path)
    except OSError:
        pass


def spool(record: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        # A backend outage must not fill the developer's disk. Drop the oldest
        # half, since recent context is what the UI is waiting on.
        if SPOOL_PATH.exists() and SPOOL_PATH.stat().st_size > SPOOL_MAX_BYTES:
            lines = SPOOL_PATH.read_text().splitlines()
            SPOOL_PATH.write_text("\n".join(lines[len(lines) // 2 :]) + "\n")
        with SPOOL_PATH.open("a") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        pass


def spawn_uploader() -> None:
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--flush"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # Detached so a slow upload never counts against the hook timeout.
            start_new_session=True,
        )
    except OSError:
        pass


def flush() -> None:
    endpoint = os.environ.get("TOKENOMICS_ENDPOINT")
    token = os.environ.get("TOKENOMICS_TOKEN")
    if not endpoint or not token or not SPOOL_PATH.exists():
        return

    lock = STATE_DIR / "flush.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        # A stale lock from a killed uploader would wedge uploads forever.
        try:
            if time.time() - lock.stat().st_mtime < 60:
                return
            lock.unlink()
        except OSError:
            return
    except OSError:
        return

    try:
        # Rename rather than read-then-unlink: a concurrent spool() call
        # landing between this function's read and its unlink would otherwise
        # have its write silently discarded when the unlink deleted the file
        # out from under it. A rename is atomic, and any spool() call after it
        # opens a fresh file at SPOOL_PATH rather than writing into a file
        # about to vanish. Found against a real vendor: kimi-cli's hook
        # engine runs every hook subprocess for one event in parallel
        # (`asyncio.gather`, unlike the sequential dispatch every other agent
        # this hook supports uses), so two hooks for the same event -- or
        # PostToolUse's own fire-and-forget dispatch overlapping the next
        # event -- routinely spool concurrently, and the race was an observed
        # dropped SessionInterval, not a theoretical one.
        drain_path = STATE_DIR / f"spool.draining.{os.getpid()}.jsonl"
        try:
            SPOOL_PATH.rename(drain_path)
        except OSError:
            return

        try:
            pending = drain_path.read_text().splitlines()
        except OSError:
            return
        finally:
            try:
                drain_path.unlink()
            except OSError:
                pass

        unsent = []
        for start in range(0, len(pending), BATCH_SIZE):
            batch = [
                json.loads(line) for line in pending[start : start + BATCH_SIZE] if line.strip()
            ]
            if not batch:
                continue
            ok, policy = _post(endpoint, token, batch)
            if policy:
                # Rides the response of a request we were making anyway. A
                # fetch endpoint of its own would be one more request per
                # machine per hour to learn something that changes twice a
                # year, and one more thing to fail when the network is bad.
                _write_json(REPO_POLICY_PATH, policy)
            if not ok:
                unsent.extend(pending[start:])
                break

        if unsent:
            try:
                with SPOOL_PATH.open("a") as handle:
                    handle.write("\n".join(unsent) + "\n")
            except OSError:
                pass
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def _post(endpoint: str, token: str, batch: list[dict]) -> tuple[bool, dict | None]:
    """Upload one batch. Returns (accepted, the policy the server sent back)."""
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/api/v1/ingest/session-context",
        data=json.dumps({"records": batch}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": f"tokenomics-hook/{SCHEMA_VERSION}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as response:
            ok = 200 <= response.status < 300
            policy = None
            if ok:
                try:
                    body = json.loads(response.read().decode("utf-8"))
                    candidate = body.get("policy")
                    if isinstance(candidate, dict):
                        policy = candidate
                except (ValueError, OSError, AttributeError):
                    # A backend that answers 202 without a policy is a backend
                    # a release behind, not a failure. Keep whatever we had.
                    pass
            return ok, policy
    except urllib.error.HTTPError as exc:
        # 4xx will never be accepted; drop it rather than blocking every later
        # record behind it.
        return 400 <= exc.code < 500, None
    except (urllib.error.URLError, OSError, ValueError):
        return False, None


# --------------------------------------------------------------------------
# doctor (--doctor, optionally with --json)
# --------------------------------------------------------------------------
#
# Ported idea, not code, from codeburn's own `doctor.ts` (MIT; credited in the
# repository's third-party notices): a check reports {ok, detail, hint}
# rather than a bare boolean, because the interesting fact is usually the
# reason, not the pass/fail; an ambient platform variable (APPDATA on
# Windows, HOME everywhere) is never named as the culprit in a hint, only a
# deliberate override; and a config file that exists but never mentions this
# hook gets a different verdict from one that does not exist at all -- two
# very different fixes look identical as a single boolean.
#
# `status` uses backend/onboarding/verify.py's vocabulary (ok/partial/waiting)
# rather than codeburn's, so a customer reading both diagnostics sees one
# vocabulary for "is telemetry flowing" everywhere in the product.

# Where each agent we support keeps whatever file would carry the hooks block
# that wires up this file, first match wins. Kept in sync with
# backend/onboarding/agent_configs.py (CONFIG_PATHS, REASONIX_SETTINGS_PATH,
# GEMINI_CLI_SETTINGS_PATH, QWEN_CODE_SETTINGS_PATH) and the per-agent
# onboarding descriptors by test_hook_doctor.py's probe-root agreement test --
# this hook is standalone and cannot import that module, the same reason
# UNSCOPED above is pinned by a regex read of this file's own source rather
# than a shared import. OpenCode has no onboarding descriptor yet (reached
# only through agent/adapters/), so it is not in this table.
DOCTOR_PROBE_ROOTS: dict[str, list[tuple[str, str]]] = {
    "claude_code": [
        ("~/.claude/settings.json", "user settings"),
        (
            "~/Library/Application Support/ClaudeCode/managed-settings.json",
            "macOS managed settings",
        ),
        ("/etc/claude-code/managed-settings.json", "Linux managed settings"),
    ],
    "codex": [("~/.codex/hooks.json", "hooks config")],
    "gemini_cli": [("~/.gemini/settings.json", "settings")],
    "qwen_code": [("~/.qwen/settings.json", "settings")],
    "copilot": [("~/.copilot/hooks.json", "hooks config")],
    "cursor": [("~/.cursor/hooks.json", "hooks config")],
    "dsh": [("~/.dsh/cordis.patch.yml", "home patch")],
    "kimi_cli": [("~/.kimi/config.toml", "config")],
    "goose": [("~/.agents/plugins/tokenomics/hooks/hooks.json", "hooks plugin")],
    "reasonix": [("~/.reasonix/settings.json", "settings")],
}

# Set by the OS/desktop session for every process, not a deliberate user
# choice -- never named as the culprit in a hint. Mirrors codeburn's own
# AMBIENT_ENV_VARS split (Windows sets APPDATA/LOCALAPPDATA for everyone).
_DOCTOR_AMBIENT_ENV_VARS = frozenset({"APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE"})

# Every env var this hook itself reads, shown when set: a customer debugging
# "nothing is arriving" needs to see what they overrode, not guess at it.
_DOCTOR_ENV_VARS = (
    "TOKENOMICS_ENDPOINT",
    "TOKENOMICS_STATE_DIR",
    "TOKENOMICS_AGENT",
    "TOKENOMICS_LINE_ATTRIBUTION",
    "TOKENOMICS_REPO_ALLOW",
    "TOKENOMICS_COLLECT_LOCAL_REPOS",
    "TOKENOMICS_COLLECT_UNKNOWN_REPOS",
    "TOKENOMICS_HASH_PATHS",
    "TOKENOMICS_PATH_SALT",
)

DOCTOR_ENDPOINT_TIMEOUT_S = 5.0


def _redact_token(token: str) -> str:
    """Last 4 characters only, computed at collection -- the raw value must
    never enter the report dict, so nothing downstream (a bug report, a
    support paste, --json piped somewhere) can leak it."""
    if not token:
        return ""
    return f"...{token[-4:]}" if len(token) > 4 else "...set"


def _check_credentials() -> dict:
    endpoint = os.environ.get("TOKENOMICS_ENDPOINT") or ""
    token = os.environ.get("TOKENOMICS_TOKEN") or ""
    ok = bool(endpoint) and bool(token)
    shown_token = _redact_token(token) or "(unset)"
    detail = f"TOKENOMICS_ENDPOINT={endpoint or '(unset)'} TOKENOMICS_TOKEN={shown_token}"
    if ok:
        hint = ""
    elif not endpoint and not token:
        hint = "TOKENOMICS_ENDPOINT and TOKENOMICS_TOKEN are both unset; nothing can be uploaded."
    elif not endpoint:
        hint = "TOKENOMICS_ENDPOINT is unset; the hook has a token but nowhere to send it."
    else:
        hint = (
            "TOKENOMICS_TOKEN is unset; the hook has an endpoint but no credential "
            "to authenticate with."
        )
    return {"id": "credentials", "label": "Credentials", "ok": ok, "detail": detail, "hint": hint}


def _probe_endpoint(endpoint: str, token: str) -> dict:
    """POST `{"records": []}` and classify the response.

    An empty batch is not a special case for the server -- it is the
    smallest request that still exercises auth and routing without spooling
    or uploading anything real. 2xx/401/429/5xx/timeout each get a distinct
    hint because they point at different fixes (a bad token is not the same
    problem as a firewall, and neither is the same as "try again").
    """
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/api/v1/ingest/session-context",
        data=json.dumps({"records": []}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": f"tokenomics-hook/{SCHEMA_VERSION}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=DOCTOR_ENDPOINT_TIMEOUT_S) as response:
            status_code = response.status
            if 200 <= status_code < 300:
                return {"ok": True, "detail": f"HTTP {status_code}", "hint": ""}
            return {
                "ok": False,
                "detail": f"HTTP {status_code}",
                "hint": f"Unexpected status {status_code} for an empty batch.",
            }
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            hint = (
                "The token was rejected. Check TOKENOMICS_TOKEN is a current ingest "
                "key for this tenant."
            )
        elif exc.code == 429:
            hint = "Rate limited. The endpoint is reachable; back off and try again shortly."
        elif 500 <= exc.code < 600:
            hint = "Server error. The endpoint is reachable but the backend may be degraded."
        else:
            hint = f"Unexpected status {exc.code} for an empty batch."
        return {"ok": False, "detail": f"HTTP {exc.code}", "hint": hint}
    # socket.timeout only became an alias of TimeoutError in Python 3.10; this
    # file's floor is 3.8, where it is a plain OSError subclass and this
    # branch would silently stop matching without both named explicitly.
    except (socket.timeout, TimeoutError):  # noqa: UP041
        return {
            "ok": False,
            "detail": "timed out",
            "hint": f"No response within {DOCTOR_ENDPOINT_TIMEOUT_S:.0f}s. Check the network path "
            f"(VPN, proxy, firewall) to {endpoint}.",
        }
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return {
                "ok": False,
                "detail": "timed out",
                "hint": f"No response within {DOCTOR_ENDPOINT_TIMEOUT_S:.0f}s. Check the network "
                f"path (VPN, proxy, firewall) to {endpoint}.",
            }
        return {
            "ok": False,
            "detail": str(reason),
            "hint": (
                f"Could not connect to {endpoint}. "
                "Check TOKENOMICS_ENDPOINT and DNS/network access."
            ),
        }
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "detail": str(exc),
            "hint": "Unexpected error contacting the endpoint.",
        }


def _check_endpoint() -> dict:
    endpoint = os.environ.get("TOKENOMICS_ENDPOINT") or ""
    token = os.environ.get("TOKENOMICS_TOKEN") or ""
    if not endpoint:
        return {
            "id": "endpoint",
            "label": "Ingest endpoint",
            "ok": False,
            "detail": "no endpoint configured",
            "hint": "Set TOKENOMICS_ENDPOINT before this check can reach anything.",
        }
    try:
        result = _probe_endpoint(endpoint, token)
    except Exception as exc:  # a probe must never take the whole report down
        result = {"ok": False, "detail": str(exc), "hint": "Unexpected error probing the endpoint."}
    return {
        "id": "endpoint",
        "label": "Ingest endpoint",
        "ok": result["ok"],
        "detail": f"{endpoint}: {result['detail']}",
        "hint": result["hint"],
    }


def _check_state_dir() -> dict:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        probe = STATE_DIR / f".doctor-probe-{os.getpid()}"
        probe.write_text("ok")
        probe.unlink()
        return {
            "id": "state_dir",
            "label": "State directory",
            "ok": True,
            "detail": str(STATE_DIR),
            "hint": "",
        }
    except OSError as exc:
        return {
            "id": "state_dir",
            "label": "State directory",
            "ok": False,
            "detail": str(STATE_DIR),
            "hint": f"Cannot write here ({exc}). Uploads and line attribution both need this "
            "directory to be writable by whatever user runs this hook.",
        }


def _check_spool() -> dict:
    if not SPOOL_PATH.exists():
        return {"id": "spool", "label": "Upload spool", "ok": True, "detail": "empty", "hint": ""}
    try:
        stat = SPOOL_PATH.stat()
        count = sum(1 for line in SPOOL_PATH.read_text().splitlines() if line.strip())
    except OSError as exc:
        return {
            "id": "spool",
            "label": "Upload spool",
            "ok": False,
            "detail": "unreadable",
            "hint": str(exc),
        }
    if count == 0:
        return {"id": "spool", "label": "Upload spool", "ok": True, "detail": "empty", "hint": ""}
    age_s = max(0.0, time.time() - stat.st_mtime)
    return {
        "id": "spool",
        "label": "Upload spool",
        "ok": False,
        "detail": f"{count} record(s) queued, oldest write {age_s:.0f}s ago",
        "hint": "Uploads are failing; run `python3 <this file> --flush` to retry, or check the "
        "credentials and endpoint checks above.",
    }


def _check_git() -> dict:
    try:
        result = subprocess.run(
            ("git", "--version"), capture_output=True, text=True, timeout=GIT_TIMEOUT_S
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "id": "git",
            "label": "git",
            "ok": False,
            "detail": "not found",
            "hint": f"`git` did not run ({exc}); repository and branch cannot be resolved without "
            "it, so every session lands with no repo context.",
        }
    if result.returncode != 0:
        return {
            "id": "git",
            "label": "git",
            "ok": False,
            "detail": "git --version failed",
            "hint": "git is on the PATH but returned an error; check the PATH this process runs "
            "with (a GUI-launched IDE often has a different PATH from a terminal).",
        }
    version = result.stdout.strip() or "git (version unknown)"
    repo = resolve_repo(os.getcwd())
    if repo:
        detail = f"{version}, inside {repo.get('repo_name') or repo.get('worktree_root')}"
        hint = ""
    else:
        detail = f"{version}, not inside a git worktree right now"
        hint = (
            "That is fine for this check by itself, but a session started outside a worktree "
            "reports no repository at all."
        )
    return {"id": "git", "label": "git", "ok": True, "detail": detail, "hint": hint}


def _check_python() -> dict:
    ok = sys.version_info >= (3, 8)
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    detail = f"{version} ({sys.executable})"
    hint = (
        ""
        if ok
        else "Python 3.8 or later is required; this hook relies on stdlib features unavailable "
        "before it."
    )
    return {"id": "python", "label": "Python", "ok": ok, "detail": detail, "hint": hint}


def _env_overrides() -> list[dict]:
    """Every env var this hook reads that is actually set, redacting the one
    credential among them. Ambient platform variables are fingerprinted
    nowhere here because they carry no user intent to show."""
    out = []
    for name in _DOCTOR_ENV_VARS:
        if name in _DOCTOR_AMBIENT_ENV_VARS:
            continue
        value = os.environ.get(name)
        if value:
            out.append({"name": name, "value": value})
    token = os.environ.get("TOKENOMICS_TOKEN")
    if token:
        out.append({"name": "TOKENOMICS_TOKEN", "value": _redact_token(token)})
    return out


def _check_one_agent(agent: str, roots: list[tuple[str, str]]) -> dict:
    """Two-stage: does the config file exist, and does it mention this hook.

    Those are different failures with different fixes -- a missing file means
    the agent was never configured for Tokenomics at all, while a file that exists
    but says nothing about `cc_context.py` means it is configured for
    something else (or a stale config from before the hook was added).
    """
    for raw_path, label in roots:
        path = Path(os.path.expanduser(raw_path))
        if not path.exists():
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError:
            text = ""
        hook_entry = "cc_context.py" in text
        return {
            "agent": agent,
            "config_path": str(path),
            "config_label": label,
            "config_exists": True,
            "hook_entry": hook_entry,
            "verdict": "configured" if hook_entry else "config found, hook not wired in",
        }
    first_path, first_label = roots[0] if roots else ("", "")
    return {
        "agent": agent,
        "config_path": str(Path(os.path.expanduser(first_path))) if first_path else "",
        "config_label": first_label,
        "config_exists": False,
        "hook_entry": False,
        "verdict": "not configured (no config file found)",
    }


def _doctor_status(checks: list[dict]) -> str:
    """backend/onboarding/verify.py's own vocabulary: none ok is `waiting`
    (nothing has happened yet), all ok is `ok`, anything in between is
    `partial`. Kept as its own function so the classification rule is
    testable independently of which real checks happen to be healthy on the
    machine running the test -- git and Python resolving is a property of
    the host, not of whether telemetry is actually flowing, so a real
    `doctor_report()` on any normal developer machine can never reach
    `waiting` even with no credentials configured at all.
    """
    if not any(check["ok"] for check in checks):
        return "waiting"
    if all(check["ok"] for check in checks):
        return "ok"
    return "partial"


def doctor_report() -> dict:
    checks = []
    for builder in (
        _check_credentials,
        _check_endpoint,
        _check_state_dir,
        _check_spool,
        _check_git,
        _check_python,
    ):
        try:
            checks.append(builder())
        except Exception as exc:  # one check's bug must not blank the report
            checks.append(
                {
                    "id": getattr(builder, "__name__", "unknown"),
                    "label": getattr(builder, "__name__", "unknown"),
                    "ok": False,
                    "detail": "",
                    "hint": f"This check failed to run: {exc}",
                }
            )

    overall = _doctor_status(checks)

    try:
        agents = [_check_one_agent(agent, roots) for agent, roots in DOCTOR_PROBE_ROOTS.items()]
    except Exception:
        agents = []

    return {
        "status": overall,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "current_agent": agent_name(),
        "checks": checks,
        "env_overrides": _env_overrides(),
        "agents": agents,
    }


def _print_doctor_report(report: dict) -> None:
    print(f"tokenomics doctor -- status: {report['status']} ({report['generated_at']})")
    print(f"current agent: {report['current_agent']}")
    print()
    for check in report["checks"]:
        mark = "OK" if check["ok"] else "!!"
        print(f"[{mark}] {check['label']}: {check['detail']}")
        if check["hint"]:
            print(f"     -> {check['hint']}")
    if report["env_overrides"]:
        print()
        print("env overrides:")
        for override in report["env_overrides"]:
            print(f"  {override['name']}={override['value']}")
    print()
    print(f"{'agent':<14} {'hook entry':<11} {'config path'}")
    for row in report["agents"]:
        marker = " (current)" if row["agent"] == report["current_agent"] else ""
        hook = "yes" if row["hook_entry"] else "no"
        print(f"{row['agent']:<14} {hook:<11} {row['config_path']}  -- {row['verdict']}{marker}")


def main() -> int:
    if "--doctor" in sys.argv:
        report = doctor_report()
        if "--json" in sys.argv:
            print(json.dumps(report))
        else:
            _print_doctor_report(report)
        return 0

    if "--flush" in sys.argv:
        flush()
        return 0

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0

    record = build_record(payload, phase=_arg("--phase"))
    if record and should_emit(record):
        spool(record)
        spawn_uploader()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException:
        # A telemetry hook that can fail a tool call is worse than no telemetry.
        sys.exit(0)
