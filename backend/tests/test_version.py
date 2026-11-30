"""common.version reads the single source of truth, and never raises.

The version is a correctness claim end to end: pyproject.toml says what the
product is, and every other place that names a version (the health payload,
a release tag, the GHCR image tag) has to trace back to it or two of those
places can quietly say different things.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from common import version as version_module


@pytest.fixture(autouse=True)
def _clear_version_cache():
    # get_version() is lru_cache'd for the life of the process; a test that
    # monkeypatches BASE_DIR needs a clean cache before and after, or an
    # earlier test's answer leaks into this one.
    version_module.get_version.cache_clear()
    yield
    version_module.get_version.cache_clear()


def test_get_version_matches_pyproject_toml_in_a_real_checkout():
    repo_root = Path(__file__).resolve().parents[2]
    expected = tomllib.loads((repo_root / "pyproject.toml").read_text())["project"]["version"]

    assert version_module.get_version() == expected


def test_get_version_falls_back_when_no_pyproject_toml_is_reachable(settings, tmp_path):
    # A directory with no pyproject.toml anywhere nearby -- simulates a
    # runtime image that failed to copy the file in, which must degrade the
    # health payload, not crash it (CLAUDE.md invariant 10).
    settings.BASE_DIR = tmp_path / "backend"
    (tmp_path / "backend").mkdir()

    assert version_module.get_version() == "0.0.0-unknown"


def test_get_version_reads_the_runtime_image_layout(settings, tmp_path):
    # BASE_DIR/pyproject.toml is the shape the Dockerfile produces (copied
    # alongside backend/'s contents rather than one level up).
    base_dir = tmp_path / "app"
    base_dir.mkdir()
    (base_dir / "pyproject.toml").write_text('[project]\nversion = "9.9.9"\n')
    settings.BASE_DIR = base_dir

    assert version_module.get_version() == "9.9.9"
