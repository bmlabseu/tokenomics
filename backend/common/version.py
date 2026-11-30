"""The application version, read once from ``pyproject.toml``.

``pyproject.toml``'s ``[project].version`` is the single source of truth
(see ``docs/releasing.md``): nothing here should ever hardcode a number that
could drift from it. The file lives in different places relative to this
module depending on how the process was started -- beside ``backend/`` in a
checkout, or copied into ``BASE_DIR`` itself in the runtime image (see the
Dockerfile's ``COPY pyproject.toml`` step, needed because the image only
ships ``backend/``, not the repository root) -- so both candidates are tried
before giving up.
"""

from __future__ import annotations

import functools
import tomllib
from pathlib import Path

from django.conf import settings

_FALLBACK = "0.0.0-unknown"


def _candidates() -> tuple[Path, ...]:
    base_dir = Path(settings.BASE_DIR)
    return (
        base_dir / "pyproject.toml",  # runtime image: copied alongside backend/
        base_dir.parent / "pyproject.toml",  # checkout: backend/ is a subdirectory
    )


@functools.lru_cache(maxsize=1)
def get_version() -> str:
    """Return the released version string, or a marker if it cannot be read.

    Never raises: a missing or unreadable ``pyproject.toml`` is a worse outcome
    for a liveness probe to surface as a crash than an "unknown" version, per
    CLAUDE.md invariant 10 (a telemetry/ops surface must not break a session).
    """
    for path in _candidates():
        try:
            data = tomllib.loads(path.read_text())
            return str(data["project"]["version"])
        except (OSError, KeyError, tomllib.TOMLDecodeError):
            continue
    return _FALLBACK
