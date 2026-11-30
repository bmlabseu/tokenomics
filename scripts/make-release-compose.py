#!/usr/bin/env python3
"""Rewrite docker-compose.yml's `build:` blocks into pinned `image:` references.

docker-compose.yml is deliberately built to `build:` locally (see its own top
comment) -- a fresh clone needs a source build, not a registry pull. A
release ships pre-built, signed images instead, so operators following
docs/releasing.md need the same compose file with every `build:` block
replaced by the `image:` the release workflow just pushed. That file is
docker-compose.release.yml, and this script is what both the release
workflow and a human generate it with.

Stdlib-only, on purpose: this is a release script, not a hook, but a YAML
dependency for two substitutions is still an unjustified one (CLAUDE.md: "do
not add a dependency without a reason you would defend in review"). A full
YAML parse+dump was considered and rejected for a sharper reason than that,
though -- docker-compose.yml carries load-bearing comments (why each build:
block exists, why frontend is proxied the way it is) that a round-trip
through a YAML library would silently drop. Line-based rewriting keeps the
rest of the file, comments included, byte-for-byte.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# One pattern per image this repository builds. Anchored on the exact
# `build: {context: ..., dockerfile: Dockerfile}` shape docker-compose.yml
# uses today (both the shared `x-app` anchor the backend services inherit,
# and the frontend service's own line) -- a compose file that changed this
# shape should fail loudly in render(), not silently ship a release compose
# that still says `build:`.
_REWRITES = (
    (
        re.compile(
            r"^(?P<indent>[ \t]*)build:\s*\{context:\s*\.,\s*dockerfile:\s*Dockerfile\}\s*$"
        ),
        "ghcr.io/bmlabseu/tokenomics",
    ),
    (
        re.compile(
            r"^(?P<indent>[ \t]*)build:\s*\{context:\s*\./web,\s*dockerfile:\s*Dockerfile\}\s*$"
        ),
        "ghcr.io/bmlabseu/tokenomics-frontend",
    ),
)


def render(source: str, version: str) -> str:
    """Return `source` with every recognised `build:` line replaced.

    Raises ValueError if a rewrite pattern never matched -- a released
    compose file that still contains `build:` is a bug in this script, not a
    warning.
    """
    out: list[str] = []
    hits = [0] * len(_REWRITES)

    for line in source.splitlines(keepends=True):
        for i, (pattern, image) in enumerate(_REWRITES):
            match = pattern.match(line)
            if match:
                out.append(f"{match['indent']}image: {image}:{version}\n")
                hits[i] += 1
                break
        else:
            out.append(line)

    for (_, image), count in zip(_REWRITES, hits, strict=True):
        if count == 0:
            raise ValueError(
                f"no `build:` block matched for {image} -- "
                "docker-compose.yml's shape changed; update the pattern above"
            )

    return "".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="released image tag to pin to, e.g. v1.2.3")
    parser.add_argument(
        "--source",
        type=Path,
        default=REPO_ROOT / "docker-compose.yml",
        help="compose file to rewrite (default: docker-compose.yml)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "docker-compose.release.yml",
        help="where to write the result (default: docker-compose.release.yml)",
    )
    args = parser.parse_args(argv)

    rendered = render(args.source.read_text(), args.version)
    args.output.write_text(rendered)
    print(f"wrote {args.output} pinned to {args.version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
