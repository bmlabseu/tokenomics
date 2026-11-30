#!/usr/bin/env python3
"""Point the local Claude Code install at a locally running Tokenomics.

Reads the fragment `manage.py local_setup` prints on stdin and merges it into
~/.claude/settings.json. Merges rather than overwrites, records exactly what it
added in a sidecar so --remove can undo it, and backs the file up first --
this is the developer's live config, not a scratch file.

Stdlib only: it runs before any project venv is guaranteed to exist.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
SETTINGS = HOME / "settings.json"
SIDECAR = HOME / ".tokenomics-local.json"


def load(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text() or "{}")
    except json.JSONDecodeError as exc:
        sys.exit(f"{path} is not valid JSON ({exc}). Fix or move it, then re-run.")


def backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    dest = path.with_suffix(f".json.tokenomics-{int(time.time())}.bak")
    shutil.copy2(path, dest)
    return dest


def is_ours(group: dict) -> bool:
    """A hook group this script installed, identified by the script it runs."""
    return any(
        "cc_context.py" in arg for hook in group.get("hooks", []) for arg in hook.get("args", [])
    )


def strip_ours(settings: dict) -> None:
    hooks = settings.get("hooks") or {}
    for event in list(hooks):
        remaining = [g for g in hooks[event] if not is_ours(g)]
        if remaining:
            hooks[event] = remaining
        else:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)


def install(fragment: dict) -> None:
    settings = load(SETTINGS)
    previous = load(SIDECAR)

    # Drop the previous install's env keys before applying the new ones, so a
    # re-run after --rotate does not strand a revoked token.
    for key in previous.get("env_keys", []):
        settings.get("env", {}).pop(key, None)
    strip_ours(settings)

    env = fragment.get("env", {})
    if env:
        settings.setdefault("env", {}).update(env)

    for event, groups in (fragment.get("hooks") or {}).items():
        settings.setdefault("hooks", {}).setdefault(event, []).extend(groups)

    saved = backup(SETTINGS)
    HOME.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(settings, indent=2) + "\n")
    SIDECAR.write_text(json.dumps({"env_keys": sorted(env)}, indent=2) + "\n")

    print(f"Wrote {SETTINGS}")
    if saved:
        print(f"Backup {saved}")
    events = ", ".join(fragment.get("hooks") or {}) or "none"
    print(f"       {len(env)} env vars, hooks on {events}")


def remove() -> None:
    if not SETTINGS.exists():
        print(f"{SETTINGS} does not exist; nothing to remove.")
        return

    settings = load(SETTINGS)
    for key in load(SIDECAR).get("env_keys", []):
        settings.get("env", {}).pop(key, None)
    if not settings.get("env"):
        settings.pop("env", None)
    strip_ours(settings)

    saved = backup(SETTINGS)
    SETTINGS.write_text(json.dumps(settings, indent=2) + "\n")
    SIDECAR.unlink(missing_ok=True)
    print(f"Removed Tokenomics settings from {SETTINGS}")
    if saved:
        print(f"Backup {saved}")


def show() -> None:
    settings = load(SETTINGS)
    env = settings.get("env", {})
    owned = load(SIDECAR).get("env_keys", [])
    if not owned:
        print("Tokenomics is not configured in this Claude Code install.")
        return
    print(f"{SETTINGS}")
    for key in owned:
        value = env.get(key, "(missing)")
        if "TOKEN" in key or "HEADERS" in key:
            value = value[:16] + "…" if len(value) > 16 else value
        print(f"  {key} = {value}")
    events = [e for e, g in (settings.get("hooks") or {}).items() if any(map(is_ours, g))]
    print(f"  hooks: {', '.join(events) or 'none'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remove", action="store_true", help="Undo a previous install")
    parser.add_argument("--show", action="store_true", help="Print current configuration")
    parser.add_argument(
        "--print-token",
        action="store_true",
        help="Print the installed ingest key, so a re-run can reuse it instead of "
        "revoking a key the running Claude Code is still using.",
    )
    args = parser.parse_args()

    if args.remove:
        return remove()
    if args.show:
        return show()
    if args.print_token:
        print(load(SETTINGS).get("env", {}).get("TOKENOMICS_TOKEN", ""))
        return

    payload = json.loads(sys.stdin.read())
    fragment = payload.get("settings", payload)
    if not fragment.get("env", {}).get("TOKENOMICS_TOKEN"):
        sys.exit(
            "No ingest key in the payload. The local key already exists and its "
            "plaintext cannot be recovered -- re-run with `make claude-rotate`."
        )
    install(fragment)


if __name__ == "__main__":
    main()
