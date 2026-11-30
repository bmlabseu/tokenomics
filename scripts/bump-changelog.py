#!/usr/bin/env python3
"""Rename CHANGELOG.md's `## [Unreleased]` section to a dated version heading.

Used by `make release VERSION=x.y.z` (see the Makefile). Pulled out into its
own script rather than living as inline shell there: quoting a multi-line
substitution correctly inside a Makefile recipe is its own source of bugs,
and this way `make release`'s own test coverage is just Python.
"""

from __future__ import annotations

import argparse
import datetime
import sys
from pathlib import Path

MARKER = "## [Unreleased]"


def bump(text: str, version: str, date: str) -> str:
    """Return `text` with a new `## [version] - date` heading under Unreleased.

    Leaves an empty `## [Unreleased]` above the new heading -- Keep a
    Changelog's convention, and what the next PR that lands on main after
    this release needs, rather than every post-release change having to
    remember to add the header back.
    """
    if MARKER not in text:
        raise ValueError("CHANGELOG.md has no '## [Unreleased]' section")
    if f"## [{version}]" in text:
        raise ValueError(f"CHANGELOG.md already has a section for {version}")

    heading = f"## [{version}] - {date}"
    return text.replace(MARKER, f"{MARKER}\n\n{heading}", 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="released version, e.g. 1.2.3 (no leading v)")
    parser.add_argument("--changelog", type=Path, default=Path("CHANGELOG.md"))
    parser.add_argument("--date", default=datetime.datetime.now(datetime.UTC).date().isoformat())
    args = parser.parse_args(argv)

    try:
        args.changelog.write_text(bump(args.changelog.read_text(), args.version, args.date))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"{args.changelog}: [Unreleased] -> [{args.version}] - {args.date}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
